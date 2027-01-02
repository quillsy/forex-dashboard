"""Prices with unsupported precision must not turn into zeroes or partial scores."""
from unittest import TestCase
from unittest.mock import Mock, patch

import official_yields as src
import test_free_sources as benchmarks
import test_official_yields as samples

SMALL = "0." + "0"*400 + "1"
ABOVE = "30." + "0"*35 + "1"


class NominalPrecision(TestCase):
    def test_treasury_in_both_formats(self):
        for raw in (SMALL, ABOVE, "2.001","2.01001"):
            with self.assertRaises(ValueError):
                src.parse_treasury_2y(samples.treasury_fixture().replace("4.37",raw),
                                      samples.NOW, now=samples.NOW)
            with self.assertRaises(ValueError):
                src.parse_treasury_textview_2y(samples.sortable_treasury_table().replace("4.37", raw),
                                               samples.NOW, "202609", now=samples.NOW)
        for raw, value in (("0.00000",0.),("2.0100",2.01),("30",30.)):
            self.assertEqual(src._treasury_value(raw),value)

    def test_japan_latest_and_optional_tenors_are_independent(self):
        header = "Interest Rate (September 2026),,,(Unit : %)\nDate,5Y,2Y,10Y\n"
        for raw in (SMALL, ABOVE, "2.0001","2.01301"):
            rows = header+"2026/9/3,1.1,1.1,2.1\n2026/9/4,0.0,"+raw+",1.1\n"
            with self.assertRaises(ValueError):
                src.parse_japan_mof_2y(rows,samples.NOW,now=samples.NOW)
            opt = header+"2026/9/4,"+raw+",-0.00100,0.0000\n"
            result = src.parse_japan_mof_2y(opt,samples.NOW,now=samples.NOW)
            self.assertNotIn("yield_5y",result)
            self.assertEqual((result["value"],result["yield_10y"]),(-0.001,0.))

    def test_malformed_optional_treasury_leg_does_not_hide_2y(self):
        data = samples.treasury_fixture().replace("</m:properties>",
            '<d:BC_5YEAR m:type="Edm.Double">0.10001</d:BC_5YEAR>'
            '<d:BC_10YEAR m:type="Edm.Double">0.00000</d:BC_10YEAR></m:properties>')
        result = src.parse_treasury_2y(data,samples.NOW,now=samples.NOW)
        self.assertNotIn("yield_5y",result)
        self.assertEqual((result["value"],result["yield_10y"]),(4.37,0.))

    def test_benchmark_precision_and_real_zero(self):
        demo=benchmarks.FreeSources()
        demo.setUp()
        for raw in (SMALL, ABOVE, "2.001","-5.0000000000000000001"):
            self.assertIsNone(demo.bbk(extra=f"2025-09-05,{raw},\n"))
        for raw,value in (("-0.010",-.01),("0.0000",0.),("30.000",30.)):
            self.assertEqual(demo.bbk(extra=f"2025-09-05,{raw},\n")["value"].tolist()[-1],value)

    def test_canadian_hold_and_offline_values(self):
        context=benchmarks.load_sources()
        read=context["get_official_2y_data"]
        self.assertIsNone(read("CAD","2025-09-05"))
        context["requests"].get.assert_not_called()
        series="BD.CDN.2YR.DQ.YLD"
        payload={"seriesDetail":{series:{"label":"Benchmark bond yield, 2-year"}}}
        reply=benchmarks.FreeSources.benchmark_response("CAD", json=lambda:payload)
        context["requests"].get=Mock(return_value=reply)
        with patch("source_contracts.publication_hold",return_value=None):
            for raw in (SMALL, ABOVE, "2.001",2.001):
                payload["observations"]=[{"d":"2025-09-05",series:{"v":raw}}]
                self.assertIsNone(read("CAD","2025-09-05"))
