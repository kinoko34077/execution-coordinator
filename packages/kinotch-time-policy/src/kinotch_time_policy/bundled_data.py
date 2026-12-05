"""Reviewed immutable observation literals; not an external cache."""

# Exact official GET/parser observations on 2026-12-04, EC #235.
# Each record: year, observation UTC, official page SHA-256, normalized
# annual revision, holiday dates and makeup dates (MM-DD within that year).
# The reviewed locator and annual observation are updated together.
_NOTICE_LOCATORS = (
    (2026, "https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm",
     "国办发明电〔2025〕7号", "2025-11-04"),
    (2027, "https://www.gov.cn/zhengce/content/202611/content_7085101.htm",
     "国办发明电〔2026〕10号", "2026-11-05"),
)

# Negative-only reviewed correction receipts: year, publication date, direct
# official source, original UTC observation and document SHA-256.
# Empty until a real independently reviewed correction is available.
_CORRECTION_FENCES = ()

_ANNUAL = (
    (2026, "2026-12-04T10:16:22+00:00",
     "0b9d4b2b07360bc0915ff929709a738f1297abf3d11d3a606861faee7e9be535",
     "d19d80203062835c915c141f53d699681c79795af71d8569a721bda3ef7af297",
     ("01-01", "01-02", "01-03", "02-15", "02-16", "02-17", "02-18",
      "02-19", "02-20", "02-21", "02-22", "02-23", "04-04", "04-05",
      "04-06", "05-01", "05-02", "05-03", "05-04", "05-05", "06-19",
      "06-20", "06-21", "09-25", "09-26", "09-27", "10-01", "10-02",
      "10-03", "10-04", "10-05", "10-06", "10-07"),
     ("01-04", "02-14", "02-28", "05-09", "09-20", "10-10")),
    (2027, "2026-12-04T10:16:22+00:00",
     "ab3c398d86bb5215ee49bb03b5f0d8bc14810d54b752e8a806608388564ec9dc",
     "acbeec5103c353165aa928280eb82e2dc7a019a399bd3a152e50040da1f9e6b7",
     ("01-01", "01-02", "01-03", "02-05", "02-06", "02-07", "02-08",
      "02-09", "02-10", "02-11", "02-12", "02-13", "04-03", "04-04",
      "04-05", "05-01", "05-02", "05-03", "05-04", "05-05", "06-09",
      "09-15", "10-01", "10-02", "10-03", "10-04", "10-05", "10-06",
      "10-07"),
     ("01-31", "02-14", "05-08", "09-26", "10-09")),
)

# The exact English supported pricing clause was verified by the existing
# official parser, against this response hash and CDN-adjusted observation.
_PRICE_OBSERVED = "2026-12-04T09:28:15+00:00"
_PRICE_PAGE_SHA256 = "92048d20fbc5dd6be1f045cb3d09c706a8a60262f638cfe5f2688be0053ed157"

_PRICE_SOURCE_URL = "https://api-docs.deepseek.com/quick_start/pricing/"
