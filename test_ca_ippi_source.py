"""Synthetic WDS and full-table shapes only. No network, files or live prices."""
import copy
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import stat
import unittest
import warnings
import zipfile
from zoneinfo import ZoneInfo

from ca_ippi_source import normalize

UTC = timezone.utc
LOCAL = ZoneInfo("America/Toronto")
RELEASE = datetime(2027, 1, 21, 13, 30, tzinfo=UTC)
NAPCS = "North American Product Classification System (NAPCS)"
NAMES = ["Total, Industrial product price index (IPPI)",
         "Total Industrial product price index (IPPI), excluding energy and petroleum products"]
FRENCH = ["Total, Indice des prix des produits industriels (IPPI)",
          "Total d'Indice des prix des produits industriels (IPPI), excluant les produits énergétiques et du pétrole"]
EXPECTED = ((1001, 1012, 1013), (1201, 1212, 1213))


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def _csv(rows):
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue().encode("utf-8-sig")


class _Streaming(io.BytesIO):
    def seek(self, *args):
        raise io.UnsupportedOperation


def _zip(values, metadata, *, extra=(), stream=False, link=False):
    out = _Streaming() if stream else io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        name = "18100265.csv"
        if link:
            name = zipfile.ZipInfo(name)
            name.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(name, values)
        z.writestr("18100265_MetaData.csv", metadata)
        for k, value in extra:
            z.writestr(k, value)
    return out.getvalue()


def _fixture(release=RELEASE):
    local = release.astimezone(LOCAL)
    end = local.year * 12 + local.month - 1
    months = [f"{i//12:04d}-{i%12+1:02d}" for i in range(end-14, end)]
    metadata, data = [], []
    for i, vector in enumerate((1230995983, 1230995984)):
        base = dict(responseStatusCode=0, productId=18100265, vectorId=vector,
                    coordinate=f"1.{i+1}.0.0.0.0.0.0.0.0")
        metadata.append(dict(status="SUCCESS", object=dict(base, frequencyCode=6, scalarFactorCode=0, decimals=1,
            terminated=0, memberUomCode=403, SeriesTitleEn="Canada;"+NAMES[i], SeriesTitleFr="Canada;"+FRENCH[i])))
        rows = []
        for j, month in enumerate(months):
            # The prior year's comparison is from an earlier release of this same edition.
            time = local if j >= 7 else local - timedelta(days=42)
            rows.append(dict(refPer=month+"-01", refPerRaw=month+"-01", refPer2="", refPerRaw2="",
                             decimals=1, scalarFactorCode=0, symbolCode=0, statusCode=0, securityLevelCode=0,
                             frequencyCode=6, releaseTime=time.strftime("%Y-%m-%dT%H:%M"), value=(1000+200*i+j)/10))
        data.append(dict(status="SUCCESS", object=dict(base, vectorDataPoint=rows)))
    meta = [["Cube Title","Product Id","CANSIM Id","URL","Cube Notes","Archive Status","Frequency",
             "Start Reference Period","End Reference Period","Total number of dimensions"],
            ["Industrial product price index, by major product group, monthly","18100265","",
             "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1810026501","1;2",
             "CURRENT - a cube available to the public and that is current","Monthly","1956-01-01",months[-1]+"-01","2",""],
            [],["Dimension ID","Dimension name","Dimension Notes","Dimension Definitions"],
            ["1","Geography","",""],["2",NAPCS,"",""],[],
            ["Dimension ID","Member Name","Classification Code","Member ID","Parent Member ID",
             "Terminated","Member Notes","Member Definitions"],["1","Canada","[11124]","1","","","",""]]
    for i in range(24):
        name = NAMES[i] if i < 2 else "Synthetic class " + str(i)
        meta.append(["2",name,"" if i < 2 else f"[P{10+i}]",str(i+1),"" if i==0 else "1","","",""])
    meta += [[],["Symbol Legend"],["Description","Symbol"]]
    for code in ("..","<LOD","0s","A","B","C","D","E","F","...","p","r","x","t"):
        meta.append([{"p":"preliminary","r":"revised"}.get(code,"Test "+code),code,""])
    meta += [[],["Survey Code","Survey Name"],["2318","Industrial Product Price Index"],[],
             ["Subject Code","Subject Name"],["18","Prices and price indexes"],[],["Note ID","Note"],
             ["1","Synthetic history from January 1956."],["2","September 20, 2024, 2019 production values, July 2024, NAPCS 2022 Version 1.0."],[],
             ["Correction ID","Correction Date","Correction Note"]]
    table = [["REF_DATE","GEO","DGUID",NAPCS,"UOM","UOM_ID","SCALAR_FACTOR","SCALAR_ID","VECTOR",
              "COORDINATE","VALUE","STATUS","SYMBOL","TERMINATED","DECIMALS"]]
    for j, month in enumerate(months):
        for i in range(24):
            name = " ".join(meta[9+i][1:3]).strip()
            level = f"{(1000+200*i+j)/10:.1f}"
            table.append([month,"Canada","2021A000011124",name,"Index, 202001=100","403","units","0",
                          "v"+str(1230995983+i),f"1.{i+1}",level,"","","","1"])
    return metadata, data, meta, table


class IPPISource(unittest.TestCase):
    def setUp(self):
        self.meta, self.points, self.members, self.table = _fixture()
        self.wds, self.batch = _encode(self.meta), _encode(self.points)
        self.csv, self.info = _csv(self.table), _csv(self.members)
        self.archive = _zip(self.csv,self.info)

    def check(self, metadata=None, points=None, archive=None, period="2026-12", publication=RELEASE, received=RELEASE):
        return normalize(self.wds if metadata is None else metadata, self.batch if points is None else points,
                         self.archive if archive is None else archive, period, publication, received)

    def reject(self, **args):
        with self.assertRaisesRegex(ValueError, "^CA_IPPI_SOURCE_INVALID$") as caught:
            self.check(**args)
        self.assertIsNone(caught.exception.__context__)

    def test_exact_int_tenths_and_clocks(self):
        result = self.check()
        self.assertEqual(result, EXPECTED)
        self.assertTrue(all(type(v) is int for series in result for v in series))
        self.assertEqual(self.check(metadata=_encode(self.meta[::-1]),points=_encode(self.points[::-1]),
            publication=RELEASE.astimezone(LOCAL), received=RELEASE+timedelta(days=1)),EXPECTED)
        release = datetime(2027,3,18,12,30,tzinfo=UTC)
        m,p,h,c = _fixture(release)
        self.assertEqual(self.check(metadata=_encode(m),points=_encode(p),archive=_zip(_csv(c),_csv(h),stream=True),
            period="2027-02",publication=release,received=release),EXPECTED)
        for key in ("publication","received"):
            for bad in (False, "", RELEASE.replace(tzinfo=None), datetime(2027,3,14,2,30,tzinfo=LOCAL)):
                self.reject(**{key:bad})
        for delta in (-3600,1,3600,86400):
            self.reject(publication=RELEASE+timedelta(seconds=delta),received=RELEASE+timedelta(days=3))
        self.reject(received=RELEASE-timedelta(microseconds=1))
        for bad in ("2026-11","2027-01","2026-12-01","",None):
            self.reject(period=bad)

    def test_json_and_identifiers(self):
        for key, raw in (("metadata",self.wds),("points",self.batch)):
            for bad in (b"",raw+b"{}",b"[{}]",b"["*65000,b"x"*65537,raw.decode(),
                        raw.replace(b'"object":',b'"object":{},"object":',1),
                        raw.replace(b'"status":',b'"status":"FAIL","status":',1),
                        raw.replace(b'"responseStatusCode":0',b'"responseStatusCode":false',1)):
                self.reject(**{key:bad})
            parsed = json.loads(raw)
            for bad in (parsed[:1],parsed+[parsed[0]],parsed[:1]*2):
                self.reject(**{key:_encode(bad)})
            for field,value in (("vectorId",True),("vectorId",1230995984),("productId",18100266),
                                ("coordinate","1.1"),("responseStatusCode",1),("unknown",0)):
                data = copy.deepcopy(parsed)
                data[0]["object"][field] = value
                self.reject(**{key:_encode(data)})
        for field in ("frequencyCode","scalarFactorCode","decimals","terminated","SeriesTitleEn","SeriesTitleFr","memberUomCode"):
            data = copy.deepcopy(self.meta)
            data[1]["object"][field] = "other"
            self.reject(metadata=_encode(data))

    def test_finite_exact_levels_and_wds_status(self):
        for bad in (b"NaN",b"Infinity",b"-Infinity",b"true",b"null",b"100",b"100.00",b"1e2",b"0.0",
                    b"-0.0",b"-100.0",b'"100.0"',b"100.0e-500",b"1.0,"+b'"value":100.0'):
            self.reject(points=self.batch.replace(b'"value":100.0',b'"value":'+bad,1))
        for key,value in (("refPer","2025-11-02"),("refPerRaw","2025-10-01"),("refPerRaw2","x"),("refPer2",None),
                          ("statusCode",1),("statusCode",False),("symbolCode",True),("symbolCode",2),
                          ("securityLevelCode",1),("decimals",2),("scalarFactorCode",1),("frequencyCode",5)):
            pts=copy.deepcopy(self.points)
            pts[0]["object"]["vectorDataPoint"][0][key]=value
            self.reject(points=_encode(pts))

    def test_periods_and_revision_alignment(self):
        for n in (0, 1, 12, 13):
            pts=copy.deepcopy(self.points)
            del pts[1]["object"]["vectorDataPoint"][n]
            self.reject(points=_encode(pts))
        for i,when,both in ((0,"2026-03-08T02:30",True),(0,"2026-11-01T01:30",True),
                            (0,"2025-11-28T08:30",True),(0,"2026-12-09T08:30",False),
                            (0,"2027-01-21T08:31",True),(13,"2027-01-21T08:29",True),
                            (3,"2026-12-08T08:30Z",True),(12,"2027-01-20T08:30",False)):
            pts=copy.deepcopy(self.points)
            for vector in pts[:2 if both else 1]:
                vector["object"]["vectorDataPoint"][i]["releaseTime"]=when
            self.reject(points=_encode(pts),received=RELEASE+timedelta(hours=1))
        pts=copy.deepcopy(self.points)
        for vector in pts:
            array=vector["object"]["vectorDataPoint"]
            array[3]=array[4]
        self.reject(points=_encode(pts))

    def test_no_mix_even_for_any_unreturned_level(self):
        for i in range(14):
            for j in (0,1):
                row=self.table[1+24*i+j]
                before=row[10]
                row[10]="9.9"
                self.reject(archive=_zip(_csv(self.table),self.info))
                row[10]=before
        for vector in self.points:
            values=vector["object"]["vectorDataPoint"]
            values[-1]["symbolCode"]=1
            values[-2]["symbolCode"]=3
        self.reject(points=_encode(self.points))
        for i in (0,1):
            self.table[1+24*13+i][12]="p"
            self.table[1+24*12+i][12]="r"
        self.assertEqual(self.check(points=_encode(self.points),archive=_zip(_csv(self.table),self.info)),EXPECTED)

    def test_csv_members_status_and_dates(self):
        for col,bad in enumerate(("2027-01","Other","wrong","other","Index, 2020=100","17","hundreds","1",
                                  "v1230995984","1.2","NaN","F","p","t","2")):
            table=copy.deepcopy(self.table)
            table[1][col]=bad
            self.reject(archive=_zip(_csv(table),self.info))
        for row,col,bad in ((3,8,"v1230995983"),(3,9,"1.1"),(3,3,NAMES[0]),(3,8,"v1230996007"),
                            (1,10,"100.00"),(1,10,"100e0"),(1,10,""),(0,0,"GEO"),(2,11,"..")):
            table=copy.deepcopy(self.table)
            table[row][col]=bad
            self.reject(archive=_zip(_csv(table),self.info))
        for suffix in (b"\n",b"extra\n",_csv(self.table[1:2])[3:],_csv(self.table[3:4])[3:]):
            self.reject(archive=_zip(self.csv+suffix,self.info))
        self.reject(archive=_zip(_csv(self.table[:1]+self.table[2:]),self.info))
        self.table[4][10:12]=["",".."]
        self.table[5][10:12]=["","F"]
        self.assertEqual(self.check(archive=_zip(_csv(self.table),self.info)),EXPECTED)

    def test_zip_metadata_must_match(self):
        for i,k,bad in ((0,0,"Product Id"),(1,1,"18100266"),(1,5,"ARCHIVED"),(1,6,"Annual"),
                        (1,8,"2026-11-01"),(1,10,"x"),(5,1,"Other"),(8,1,"Other"),(9,1,"Other"),
                        (9,5,"t"),(10,4,"2"),(11,1,NAMES[0]),(11,3,"2"),(12,2,"[P12]"),
                        (46,0,"revised"),(52,0,"9999"),(61,1,"Other")):
            rows=copy.deepcopy(self.members)
            rows[i][k]=bad
            self.reject(archive=_zip(self.csv,_csv(rows)))
        for suffix in (b"\n",b"x,y,z\n"):
            self.reject(archive=_zip(self.csv,self.info+suffix))
        link=(b'<a href="https://www.statcan.gc.ca/en/subjects/standard/napcs/2022/index" '
              b'rel="external noopener noreferrer" target="_blank">')
        with_link=self.info.replace(b'Version 1.0.',b'Version 1.0. '+link+b'link</a>')
        self.assertEqual(self.check(archive=_zip(self.csv,with_link)),EXPECTED)
        self.reject(archive=_zip(self.csv,with_link.replace(b"2022/index",b"2023/index")))

    def test_hidden_extra_rows_columns_and_basket_changes(self):
        for i in (0, 1, 8, 11, 36, 46, 49, 58, 59, 61):
            rows=copy.deepcopy(self.members)
            rows[i].append("extra")
            self.reject(archive=_zip(self.csv,_csv(rows)))
        for key in (b"January 1956", b"2019 production values", b"July 2024", b"2022 Version 1.0"):
            self.reject(archive=_zip(self.csv,self.info.replace(key,b"changed")))
        for i in (1, 2, 3, 24):
            rows=copy.deepcopy(self.table)
            rows.append(rows[i].copy())
            rows[-1][0]="1956-01"
            self.reject(archive=_zip(_csv(rows),self.info))

    def test_zip_size_structure_and_truncation(self):
        for raw in (b"",b"x"*1_000_001,b"prefix"+self.archive,self.archive+b"tail",self.archive[:-1],
                    _zip(self.csv,self.info,link=True),_zip(b"x"*4_000_001,self.info),_zip(self.csv,b"x"*32_769)):
            self.reject(archive=raw)
        damaged=bytearray(self.archive)
        damaged[48]^=1
        self.reject(archive=bytes(damaged))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore",UserWarning)
            for name in ("18100265.csv","18100265_MetaData.csv","other.csv","../18100265.csv"):
                self.reject(archive=_zip(self.csv,self.info,extra=[(name,b"x")]))
        self.reject(archive=self.archive.replace(b"18100265.csv",b"18100266.csv"))
        self.reject(archive=self.archive.replace(b"18100265.csv",b"18100266.csv",1))


if __name__ == "__main__":
    unittest.main()
