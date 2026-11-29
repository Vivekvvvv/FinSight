"""从固定披露清单重建 A 股年报样本与行情快照。"""
import argparse
import gzip
import io
import json
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import requests
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1] / "backend/resources/annual_reports"


def extract_revenue(pages):
    for index, page in enumerate(pages, 1):
        header, _, body = page.partition("营业收入")
        compact = re.sub(r"\s+", "", header)
        if not body or "主要会计数据" not in compact or "单位：元" not in compact or "人民币" not in compact:
            continue
        row = re.match(r"\s+([\d,]+(?:\.\d+)?)\s+([\d,]+(?:\.\d+)?)", body)
        if row:
            current, prior = (value.replace(",", "") for value in row.groups())
            return {"page": index, "current": current, "prior": prior, "restated": "调整后" in compact}
    raise ValueError("未识别到人民币元口径的主要会计数据表，请复核原文")


def fetch_company(session, company):
    code = company["symbol"][:6]
    reports = []
    for source in company["reports"]:
        response = session.get(source["url"], timeout=60)
        response.raise_for_status()
        pages = [p.extract_text() or "" for p in PdfReader(io.BytesIO(response.content)).pages]
        published = date.fromisoformat(urlsplit(source["url"]).path.split("/")[2]).isoformat()
        reports.append({**source, "published": published, "pages": pages, "revenue": extract_revenue(pages)})
    response = session.get(company["price_source"], timeout=30)
    response.raise_for_status()
    rows = response.json()["data"]["sh" + code]["day"]
    closes = [[date.fromisoformat(row[0]).isoformat(), row[2]] for row in rows]
    if (not closes or closes[0][0] != "2026-07-01" or closes[-1][0] != "2026-11-27"
            or len(closes) != 102 or [d for d, _ in closes] != sorted({d for d, _ in closes})
            or any(Decimal(price) <= 0 for _, price in closes)):
        raise ValueError(f"{code} 日线快照范围或收盘价有误")
    return {"symbol": company["symbol"], "name": company["name"], "reports": reports,
            "history": {"url": company["price_source"], "closes": closes}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    manifest = (ROOT / "catalog.json").read_bytes()
    with requests.Session() as session:
        for company in json.loads(manifest):
            snapshot = fetch_company(session, company)
            data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()
            target = args.output_dir / (company["symbol"][:6] + ".json.gz")
            write_file(target, gzip.compress(data, compresslevel=9, mtime=0))
            print(target.name, flush=True)
    write_file(args.output_dir / "catalog.json", manifest)


def write_file(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        name = Path(temp.name)
    try:
        name.write_bytes(data)
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
