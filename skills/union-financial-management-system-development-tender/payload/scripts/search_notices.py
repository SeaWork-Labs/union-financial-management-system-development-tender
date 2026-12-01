#!/usr/bin/env python3
"""Fetch one page of union financial information management system development notice candidates."""

import argparse
import json
import os
import sys
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ENDPOINT = "/outer-gateway/bid/SearchProjectForAI"
DEFAULT_KEYWORDS = "工会财务信息管理系统开发"
SUCCESS_SUBCODE = "0000000000"


class QueryError(Exception):
    pass


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def default_window(today=None):
    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    return today - timedelta(days=29), today


def build_payload(start_date, end_date, keyword, area, page_number, page_id,
                  class_name="招标信息,中标信息"):
    payload = {
        "startDate": start_date,
        "endDate": end_date,
        "pageId": page_id,
        "pageNumber": page_number,
        "keyword": keyword,
        "excludeKW": "",
        "inCludeKW": "",
        "className": class_name,
        "OrderByType": "发布时间",
    }
    if area:
        payload["areaName"] = area
    return payload


def parse_response(response, requested_page_id, page_number):
    if not isinstance(response, dict):
        raise QueryError("响应格式错误：顶层必须为对象。")
    if response.get("code") != 200 or str(response.get("subCode")) != SUCCESS_SUBCODE:
        raise QueryError("接口业务状态未确认成功；已停止，不会将其解释为空结果或自动重试。")
    data = response.get("data")
    if not isinstance(data, dict):
        raise QueryError("响应结构错误：缺少分页数据对象。")
    records = data.get("data")
    if not isinstance(records, list):
        raise QueryError("响应结构错误：列表字段缺失或类型不正确。")
    if (not isinstance(data.get("pageId"), int) or isinstance(data.get("pageId"), bool)
            or data["pageId"] != requested_page_id):
        raise QueryError("响应页码与请求不一致；停止续查并保留诊断。")
    if any(not isinstance(record, dict) for record in records):
        raise QueryError("响应结构错误：列表中包含非对象记录。")
    if len(records) > page_number:
        raise QueryError("响应条数超过请求页大小；停止续查。")
    total = data.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise QueryError("响应总数缺失或类型异常；不能确认本页数据完整性。")
    has_next = data.get("hasNext")
    if not isinstance(has_next, bool):
        raise QueryError("响应分页标记缺失或类型错误；不能判断是否有下一页。")
    echoed_page_size = data.get("pageNumber")
    if echoed_page_size is not None and (
            isinstance(echoed_page_size, bool) or not isinstance(echoed_page_size, int)
            or echoed_page_size < 0):
        raise QueryError("响应页大小类型或取值无效；不能套用回显0的兼容规则。")
    continuation_available = has_next and requested_page_id >= 1
    return {
        "pageId": requested_page_id,
        "requestedPageSize": page_number,
        "echoedPageSize": echoed_page_size,
        "continuation_verified": echoed_page_size == page_number,
        "returnedCount": len(records),
        "hasNext": has_next,
        "manual_continuation_available": continuation_available,
        "next_page": requested_page_id + 1 if continuation_available else None,
        "total": total,
        "records": [sanitize_record(record) for record in records],
    }


def validate_server_url(server_url):
    parsed = urlsplit(server_url)
    if (parsed.scheme != "https" or parsed.hostname != "gate.gov-bid.com"
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise QueryError("服务地址不符合已核实的官方 HTTPS 主机要求；未发出业务请求。")
    return f"{server_url.rstrip('/')}{ENDPOINT}"


def sanitize_record(record):
    allowed_fields = (
        "id", "newsTypeName", "title", "publishTime", "areaName",
        "projectMoney", "projectClass", "purchaseType", "collectUrl",
        "sbkjBidUrl",
    )
    safe_record = {field: record[field] for field in allowed_fields if field in record}
    for source_field, target_field in (("partAInfo", "buyers"), ("agencyInfo", "agencies")):
        entries = record.get(source_field)
        if isinstance(entries, list):
            safe_record[target_field] = [
                item["name"] for item in entries
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            ]
    return safe_record


def record_identity(record):
    identifier = record.get("id")
    published = record.get("publishTime")
    if (isinstance(identifier, bool) or not isinstance(identifier, (str, int))
            or identifier == "" or not isinstance(published, str) or not published):
        raise QueryError("记录缺少有效公告ID或发布时间；停止受影响分页。")
    return str(identifier), published


def continuation_payload(previous):
    if not isinstance(previous, dict) or previous.get("hasNext") is not True:
        raise QueryError("前页没有可信的后续页依据；未发出业务查询请求。")
    page_id = previous.get("pageId")
    payload = previous.get("request")
    if (isinstance(page_id, bool) or not isinstance(page_id, int) or page_id < 1
            or not isinstance(payload, dict) or payload.get("pageId") != page_id):
        raise QueryError("前页查询上下文不完整；未发出业务查询请求。")
    required = {"startDate", "endDate", "pageId", "pageNumber", "keyword",
                "excludeKW", "inCludeKW", "className", "OrderByType"}
    if not required.issubset(payload) or set(payload) - required - {"areaName"}:
        raise QueryError("前页请求字段不符合随包契约；未发出业务查询请求。")
    page_size = payload["pageNumber"]
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 20:
        raise QueryError("前页请求页大小无效；不能使用服务回显替代请求值。")
    for field in required - {"pageId", "pageNumber"}:
        if not isinstance(payload[field], str):
            raise QueryError("前页查询条件类型错误；未发出业务查询请求。")
    try:
        start_date = date.fromisoformat(payload["startDate"])
        end_date = date.fromisoformat(payload["endDate"])
    except ValueError:
        raise QueryError("前页日期格式错误；未发出业务查询请求。") from None
    if start_date > end_date or ("areaName" in payload and not isinstance(payload["areaName"], str)):
        raise QueryError("前页日期或地区无效；未发出业务查询请求。")
    return dict(payload, pageId=page_id + 1)


def deduplicate_page(result, previous=None):
    records = result["records"]
    identities = [record_identity(record) for record in records]
    known = set()
    if previous is not None:
        entries = previous.get("seenRecords", previous.get("records"))
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise QueryError("缺少有效前页标识；不能宣称完成跨页去重。")
        known = {record_identity(record) for record in entries}
    fresh = [record for record, identity in zip(records, identities) if identity not in known]
    result["rawCount"] = len(records)
    result["duplicateCount"] = len(records) - len(fresh)
    result["returnedCount"] = len(fresh)
    result["records"] = fresh
    result["crossPageDedupChecked"] = previous is not None
    result["seenRecords"] = [
        {"id": identifier, "publishTime": published}
        for identifier, published in sorted(known | set(identities))
    ]
    if records and not fresh:
        result["manual_continuation_available"] = False
        result["next_page"] = None
        result["hasNext"] = False
        result["stopReason"] = "本页全部为已知重复记录，停止续页；不补翻页。"
    return result


def fetch_page(payload, api_key, server_url, timeout=30):
    endpoint = validate_server_url(server_url)
    query = urlencode({"key": api_key})
    request = Request(
        f"{endpoint}?{query}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with build_opener(NoRedirectHandler()).open(request, timeout=timeout) as response:
            body = response.read()
            if response.status < 200 or response.status >= 300:
                raise QueryError(f"HTTP 请求失败（状态码 {response.status}）；响应内容未输出。")
    except HTTPError as error:
        raise QueryError(f"HTTP 请求失败（状态码 {error.code}）；响应内容未输出。") from None
    except (URLError, TimeoutError, OSError):
        raise QueryError("网络请求未能取得可核验响应；请勿据此判断无商机。") from None
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise QueryError("接口返回无法解析为 JSON；已发出请求，但业务结果未核验。") from None
    return parse_response(decoded, payload["pageId"], payload["pageNumber"])


def valid_date(value):
    try:
        date.fromisoformat(value)
        return value
    except ValueError as error:
        raise argparse.ArgumentTypeError("日期请使用 YYYY-MM-DD。") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="查询工会财务信息管理系统开发采购公告候选的单页结果。")
    parser.add_argument("--start-date", type=valid_date)
    parser.add_argument("--end-date", type=valid_date)
    parser.add_argument("--keyword", default=DEFAULT_KEYWORDS)
    parser.add_argument("--area", default="")
    parser.add_argument("--page-id", type=int, default=1)
    parser.add_argument("--page-size", type=int, default=10)
    parser.add_argument("--class-name", default="招标信息,中标信息")
    parser.add_argument("--previous-result", help="读取上一页脱敏JSON，冻结条件并仅查下一页。")
    args = parser.parse_args(argv)

    previous = None
    if args.previous_result:
        supplied = sys.argv[1:] if argv is None else argv
        if any(option.split("=", 1)[0] in {
                "--start-date", "--end-date", "--keyword", "--area",
                "--page-id", "--page-size", "--class-name"} for option in supplied):
            parser.error("续页沿用前页条件，不能同时覆盖筛选参数。")
        try:
            previous = json.loads(Path(args.previous_result).read_text(encoding="utf-8-sig"))
            payload = continuation_payload(previous)
            deduplicate_page({"records": []}, previous)
        except (OSError, ValueError, QueryError):
            print("前页文件或上下文无效；未发出业务查询请求。", file=sys.stderr)
            return 2
    elif args.page_id > 1 and not (args.start_date and args.end_date):
        parser.error("手动指定后续页须提供原始日期窗口，或使用 previous-result 冻结条件。")

    if not 1 <= args.page_size <= 20 or args.page_id < 1:
        parser.error("page-size 必须为 1–20，page-id 必须为正整数。")
    if bool(args.start_date) != bool(args.end_date):
        parser.error("start-date 和 end-date 必须同时提供。")
    if args.start_date and args.start_date > args.end_date:
        parser.error("start-date 不能晚于 end-date。")
    api_key = os.environ.get("BBIAO_API_KEY", "").strip()
    if not api_key:
        print("缺少 BBIAO_API_KEY，未发出业务查询请求。请按 SKILL.md 的开通指引配置凭据。", file=sys.stderr)
        return 2
    start_date, end_date = ((args.start_date, args.end_date) if args.start_date
                            else tuple(value.isoformat() for value in default_window()))
    server_url = os.environ.get("BBIAO_SERVER_URL", "https://gate.gov-bid.com").strip()
    if previous is None:
        payload = build_payload(start_date, end_date, args.keyword, args.area,
                                args.page_size, args.page_id, args.class_name)
    try:
        result = fetch_page(payload, api_key, server_url)
        result = deduplicate_page(result, previous)
    except QueryError as error:
        print(str(error), file=sys.stderr)
        return 1
    result["query"] = {
        "startDate": payload["startDate"],
        "endDate": payload["endDate"],
        "dateField": "publishTime",
        "area": payload.get("areaName") or "全国（未传地区筛选）",
        "keyword": payload["keyword"],
    }
    result["request"] = payload
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
