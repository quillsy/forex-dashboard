"""Offline publication binding for the BFS quarterly ILO catalogue and CSV."""
from copy import deepcopy
import hashlib
import json
from unittest import TestCase

from official_quarterly_labour import CH_RIGHTS, fetch_ch_labour, select_ch_labour_resources
from test_official_quarterly_labour import ISSUED, NOW, URL, Response, Session, catalog, ch_csv


TABLE = "https://www.bfs.admin.ch/asset/de/ts-x-03.03.01.03b"


def edition():
    payload = catalog()
    payload["help"] = "CKAN"
    item = payload["result"]["results"][0]
    item.update(id="edition", private=False, isopen=False, state="active", url=TABLE,
                owner_org="bfs", issued=ISSUED, publisher={
                    "url": "https://www.bfs.admin.ch/", "name": {"de": "Bundesamt für Statistik"}})
    item["organization"].update(id="bfs", state="active", is_organization=True)
    item["resources"][0].update(state="active", package_id="edition", license=CH_RIGHTS,
                                media_type="text/csv", download_url=URL,
                                hash=hashlib.md5(ch_csv(), usedforsecurity=False).hexdigest())
    # An earlier, otherwise valid issue must not mask a broken newer one.
    older = deepcopy(item)
    older.update(id="prior", name="prior", issued="2026-05-18T06:30:00Z")
    other_url = URL.replace("123456", "123400")
    older["resources"][0].update(package_id="prior", issued=older["issued"],
                                 url=other_url, download_url=other_url)
    payload["result"].update(count=2, results=[older, item])
    return payload, item, item["resources"][0]


def session(payload, body=None):
    return Session([Response(content=json.dumps(payload).encode(), payload=payload),
                    Response(content=ch_csv() if body is None else body)])


class SwissLabourEvidence(TestCase):
    def assert_blocked(self, payload):
        client = session(payload)
        with self.assertRaises(ValueError):
            fetch_ch_labour(now=NOW, session=client)
        self.assertEqual(len(client.calls), 1)

    def test_public_projection_and_resource_licence(self):
        payload, item, resource = edition()
        item["resources"].insert(0, {"format": "HTML"})
        self.assertEqual(select_ch_labour_resources(payload, now=NOW),
                         select_ch_labour_resources(catalog(), now=NOW))
        client = session(payload)
        actual = fetch_ch_labour(now=NOW, session=client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[1][0], URL)
        self.assertEqual(actual["reuse_terms"], CH_RIGHTS)
        self.assertEqual(actual["source_url"], "https://opendata.swiss/dataset/" + item["name"])
        self.assertNotIn(resource["hash"], json.dumps(actual))

    def test_invalid_fresh_metadata_cannot_select_an_older_quarter(self):
        cases = {
            "package": {"private": 0, "state": "draft", "url": TABLE + "-other", "issued": NOW.isoformat(),
                        "owner_org": "other", "publisher": {}, "title": {"de": "other"}, "resources": []},
            "organization": {"state": "deleted", "name": "other", "is_organization": 1, "id": "other"},
            "publisher": {"name": {"de": "other"}, "url": "https://example.invalid/"},
            "csv": {"license": CH_RIGHTS + "_ask", "rights": CH_RIGHTS + "_ask", "state": "deleted",
                    "download_url": URL + "2", "format": "ODS", "media_type": "text/html",
                    "package_id": "other", "issued": "2026-05-18T06:30:00Z", "hash": "x"*32},
        }
        for area, fields in cases.items():
            for field, value in fields.items():
                for omit in (True, False):
                    with self.subTest(area=area, field=field, omit=omit):
                        payload, item, resource = edition()
                        row = {"package": item, "organization": item["organization"],
                               "publisher": item["publisher"], "csv": resource}[area]
                        if omit:
                            row.pop(field)
                        else:
                            row[field] = value
                        self.assert_blocked(payload)

    def test_complete_wire_response_requires_full_proof(self):
        self.assert_blocked(catalog())
        payload, item, resource = edition()
        item["resources"].append(dict(resource, hash="a"*32))
        self.assert_blocked(payload)
        payload, item, resource = edition()
        item["resources"].append(dict(resource, issued="2026-11-01T00:00:00Z"))
        self.assert_blocked(payload)

    def test_ambiguous_source_data_is_not_a_release(self):
        for parent in ("publisher", "package", "title"):
            payload, item, resource = edition()
            if parent == "publisher":
                item["organization"]["id"], item["owner_org"] = True, 1
            if parent == "package":
                item["id"], resource["package_id"] = True, 1
            if parent == "title":
                del item["title"], item["url"]
            self.assert_blocked(payload)
        payload, _, _ = edition()
        client = session(payload)
        response = client.responses[0]
        response.content = response.content.replace(b'"private": false', b'"private": true, "private": false')
        with self.assertRaisesRegex(ValueError, "^CH_LABOUR_CATALOG_AMBIGUOUS$"):
            fetch_ch_labour(now=NOW, session=client)
        self.assertEqual(len(client.calls), 1)

    def test_different_bytes_are_not_the_catalogued_release(self):
        payload, _, _ = edition()
        client = session(payload, ch_csv() + b"\n")
        with self.assertRaisesRegex(ValueError, "^CH_LABOUR_HASH_MISMATCH$"):
            fetch_ch_labour(now=NOW, session=client)
        self.assertEqual(len(client.calls), 2)
