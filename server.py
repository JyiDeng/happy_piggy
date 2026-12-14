#!/usr/bin/env python3
"""小猪养成日记本地服务器：静态文件 + JSON 数据落盘 API。"""
import json
import os
import socket
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data.json")
DATA_LOCK = threading.Lock()
KIND_FIELDS = {"study": "minutes", "water": "ml"}
BJ_TZ = timezone(timedelta(hours=8))
# 只把这一天（北京时间）及之后的专注同步到猪学习，避免历史数据重复。
AUTO_STUDY_FROM = "2026-12-07"


def empty_data():
    return {
        "study": {"records": []},
        "water": {"records": []},
        "focus": {"tasks": [], "records": []},
        "migrated": [],
    }


def normalize_data(obj):
    if not isinstance(obj, dict):
        raise ValueError("数据文件必须是 JSON 对象")
    result = empty_data()
    for kind in KIND_FIELDS:
        section = obj.get(kind, {})
        records = section.get("records", []) if isinstance(section, dict) else None
        if not isinstance(records, list):
            raise ValueError(f"{kind}.records 必须是数组")
        result[kind]["records"] = records
    focus = obj.get("focus", {})
    if not isinstance(focus, dict):
        raise ValueError("focus 必须是对象")
    for field in ("tasks", "records"):
        items = focus.get(field, [])
        if not isinstance(items, list):
            raise ValueError(f"focus.{field} 必须是数组")
        result["focus"][field] = items
    migrated = obj.get("migrated", [])
    if not isinstance(migrated, list):
        raise ValueError("migrated 必须是数组")
    result["migrated"] = migrated
    repair_study_links(result)
    return result


def read_data():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return normalize_data(json.load(f))
    except FileNotFoundError:
        return empty_data()


def write_data(obj):
    """原子替换文件，避免写入中断留下半份 JSON。"""
    obj = normalize_data(obj)
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, prefix=".data-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, DATA_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def validate_date(value):
    if not isinstance(value, str):
        raise ValueError("日期无效")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("日期无效") from None
    if parsed.isoformat() != value:
        raise ValueError("日期无效")
    return value


def validate_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("记录 id 无效")
    return value


def validate_ts(record):
    """可选的记录时间戳（毫秒），用于前端展示北京时间小时。"""
    ts = record.get("ts")
    if ts is None:
        return None
    if isinstance(ts, bool) or not isinstance(ts, int) or not 946684800000 <= ts <= 4102444800000:
        raise ValueError("记录时间无效")
    return ts


def validate_record(kind, record):
    if kind not in KIND_FIELDS or not isinstance(record, dict):
        raise ValueError("记录格式无效")
    field = KIND_FIELDS[kind]
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("记录数值无效")
    limit = 24 * 60 if kind == "study" else 5000
    if value > limit:
        raise ValueError("记录数值超出上限")
    result = {"id": validate_id(record.get("id")), "date": validate_date(record.get("date")), field: value}
    ts = validate_ts(record)
    if ts is not None:
        result["ts"] = ts
    focus_id = record.get("focusId")
    if focus_id is not None:
        result["focusId"] = validate_id(focus_id)
    return result


def validate_text(value, field, limit):
    if not isinstance(value, str):
        raise ValueError(f"{field}无效")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{field}不能超过 {limit} 个字符")
    return value


def validate_focus_task(raw, base=None):
    if not isinstance(raw, dict):
        raise ValueError("专注任务格式无效")
    task = dict(base or {})
    merged = dict(task)
    merged.update(raw)
    task["id"] = validate_id(merged.get("id"))
    name = validate_text(merged.get("name"), "任务名称", 60)
    if not name:
        raise ValueError("任务名称不能为空")
    task["name"] = name
    goal = merged.get("goal")
    if isinstance(goal, bool) or not isinstance(goal, int) or not 1 <= goal <= 100000:
        raise ValueError("任务目标时长无效")
    task["goal"] = goal
    task["reward"] = validate_text(merged.get("reward", ""), "奖励", 100)
    archived = merged.get("archived", False)
    if not isinstance(archived, bool):
        raise ValueError("归档状态无效")
    task["archived"] = archived
    auto_study = merged.get("autoStudy", False)
    if not isinstance(auto_study, bool):
        raise ValueError("自动同步开关无效")
    task["autoStudy"] = auto_study
    created = merged.get("createdAt", 0)
    if isinstance(created, bool) or not isinstance(created, int) or created < 0:
        raise ValueError("创建时间无效")
    task["createdAt"] = created
    return task


def validate_focus_record(raw, base=None):
    if not isinstance(raw, dict):
        raise ValueError("专注记录格式无效")
    merged = dict(base or {})
    merged.update(raw)
    record = {
        "id": validate_id(merged.get("id")),
        "taskId": validate_id(merged.get("taskId")),
    }
    for field in ("start", "end"):
        value = merged.get(field)
        if (isinstance(value, bool) or not isinstance(value, int)
                or not 946684800000 <= value <= 4102444800000):
            raise ValueError("专注时间无效")
        record[field] = value
    if record["end"] <= record["start"]:
        raise ValueError("结束时间必须晚于开始时间")
    if record["end"] - record["start"] > 24 * 3600 * 1000:
        raise ValueError("单次专注不能超过 24 小时")
    return record


def bj_date(ts):
    """毫秒时间戳对应的北京时间日期。"""
    return datetime.fromtimestamp(ts / 1000, BJ_TZ).date().isoformat()


def repair_study_links(obj):
    """把历史镜像记录的时间统一修正为专注结束的时刻。"""
    focus_by_id = {r.get("id"): r for r in obj["focus"]["records"]}
    for rec in obj["study"]["records"]:
        focus_id = rec.get("focusId")
        if focus_id is None:
            continue
        focus_rec = focus_by_id.get(focus_id)
        if not focus_rec:
            continue
        start, end = focus_rec.get("start"), focus_rec.get("end")
        if (isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, int) or not isinstance(end, int)):
            continue
        rec["date"] = bj_date(end)
        rec["ts"] = end
        rec["minutes"] = max(1, round((end - start) / 60000))


def remove_study_link(obj, focus_id):
    obj["study"]["records"] = [
        r for r in obj["study"]["records"] if r.get("focusId") != focus_id
    ]


def sync_study_for_focus(obj, task, record):
    """按任务的自动同步开关，把专注记录镜像成一条猪学习记录。"""
    study = obj["study"]["records"]
    linked = next((r for r in study if r.get("focusId") == record["id"]), None)
    should_sync = bool(task.get("autoStudy")) and bj_date(record["start"]) >= AUTO_STUDY_FROM
    if not should_sync:
        if linked:
            remove_study_link(obj, record["id"])
        return
    minutes = max(1, round((record["end"] - record["start"]) / 60000))
    # 学习页显示的是专注结束的那一刻，而不是开始的那一刻。
    mirrored = {
        "id": linked["id"] if linked else max([r.get("id", 0) for r in study] + [0]) + 1,
        "date": bj_date(record["end"]),
        "minutes": minutes,
        "ts": record["end"],
        "focusId": record["id"],
    }
    if linked:
        obj["study"]["records"] = [
            mirrored if r.get("focusId") == record["id"] else r for r in study
        ]
    else:
        study.append(mirrored)


def apply_action(payload):
    """在同一把锁内完成读、改、写，多标签页不会互相覆盖。"""
    if not isinstance(payload, dict):
        raise ValueError("请求必须是 JSON 对象")
    action = payload.get("action")
    with DATA_LOCK:
        obj = read_data()
        if action == "migrate":
            origin = payload.get("origin")
            if not isinstance(origin, str) or not origin or len(origin) > 200:
                raise ValueError("迁移来源无效")
            if origin not in obj["migrated"]:
                for kind, field in KIND_FIELDS.items():
                    records = payload.get(kind, [])
                    if not isinstance(records, list):
                        raise ValueError(f"{kind} 必须是数组")
                    existing_ids = {r.get("id") for r in obj[kind]["records"]}
                    for raw in records:
                        record = validate_record(kind, raw)
                        if record["id"] not in existing_ids:
                            obj[kind]["records"].append(record)
                            existing_ids.add(record["id"])
                obj["migrated"].append(origin)
        elif isinstance(action, str) and action.startswith("focus_"):
            tasks = obj["focus"]["tasks"]
            records = obj["focus"]["records"]
            if action == "focus_task_add":
                task = validate_focus_task(payload.get("task"))
                obj["focus"]["tasks"] = [t for t in tasks if t.get("id") != task["id"]] + [task]
            elif action == "focus_task_update":
                task_id = validate_id(payload.get("id"))
                base = next((t for t in tasks if t.get("id") == task_id), None)
                if base is None:
                    raise ValueError("专注任务不存在")
                task = validate_focus_task(payload.get("patch"), base)
                obj["focus"]["tasks"] = [task if t.get("id") == task_id else t for t in tasks]
                for focus_rec in obj["focus"]["records"]:
                    if focus_rec.get("taskId") == task_id:
                        sync_study_for_focus(obj, task, focus_rec)
            elif action == "focus_record_add":
                record = validate_focus_record(payload.get("record"))
                task = next((t for t in tasks if t.get("id") == record["taskId"]), None)
                if task is None:
                    raise ValueError("专注任务不存在")
                if all(r.get("id") != record["id"] for r in records):
                    records.append(record)
                    sync_study_for_focus(obj, task, record)
            elif action == "focus_record_update":
                record_id = validate_id(payload.get("id"))
                base = next((r for r in records if r.get("id") == record_id), None)
                if base is None:
                    raise ValueError("专注记录不存在")
                record = validate_focus_record(payload.get("patch"), base)
                task = next((t for t in tasks if t.get("id") == record["taskId"]), None)
                if task is None:
                    raise ValueError("专注任务不存在")
                obj["focus"]["records"] = [
                    record if r.get("id") == record_id else r for r in records
                ]
                sync_study_for_focus(obj, task, record)
            elif action == "focus_record_delete":
                record_id = validate_id(payload.get("id"))
                remove_study_link(obj, record_id)
                obj["focus"]["records"] = [r for r in records if r.get("id") != record_id]
            else:
                raise ValueError("未知操作")
        else:
            kind = payload.get("kind")
            if kind not in KIND_FIELDS:
                raise ValueError("记录类型无效")
            records = obj[kind]["records"]
            if action == "add":
                record = validate_record(kind, payload.get("record"))
                if all(r.get("id") != record["id"] for r in records):
                    records.append(record)
            elif action == "delete":
                record_id = validate_id(payload.get("id"))
                obj[kind]["records"] = [r for r in records if r.get("id") != record_id]
            elif action == "clear":
                day = validate_date(payload.get("date"))
                obj[kind]["records"] = [r for r in records if r.get("date") != day]
            else:
                raise ValueError("未知操作")
        write_data(obj)
        return obj


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        # 页面和接口都不允许浏览器缓存：localhost 与 127.0.0.1 是两个独立源，
        # 各自缓存一份页面，旧缓存会让其中一个地址一直显示老界面。
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def _send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/data":
            try:
                self._send_json(read_data())
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return
        super().do_GET()

    def do_POST(self):
        if self.path.split("?")[0] != "/api/data":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 2_000_000:
                raise ValueError("请求大小无效")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            self._send_json(apply_action(payload))
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
        except Exception as e:
            self._send_json({"error": str(e)}, status=500)


class DualStackHTTPServer(ThreadingHTTPServer):
    """同一份页面同时服务 localhost(::1) 和 127.0.0.1。"""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


if __name__ == "__main__":
    if not os.path.exists(DATA_FILE):
        write_data(empty_data())
    try:
        server = DualStackHTTPServer(("::", 8765), Handler)
        print("serving at http://localhost:8765 and http://127.0.0.1:8765", flush=True)
    except OSError:
        # 系统禁用 IPv6 时退回仅 IPv4，localhost 会解析到 127.0.0.1
        server = ThreadingHTTPServer(("127.0.0.1", 8765), Handler)
        print("IPv6 unavailable, serving at http://127.0.0.1:8765", flush=True)
    server.serve_forever()
