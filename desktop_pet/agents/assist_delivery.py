"""Host evidence for one explicit task. Original input paths never enter a model prompt."""
from collections import Counter
from contextlib import contextmanager
import csv
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import tempfile


MAX_INPUT = 32 * 1024 * 1024


def selected_inputs(values):
    if not isinstance(values, (list, tuple)) or len(values) > 8:
        raise ValueError("一次最多选择八个本地文件。")
    paths = []
    try:
        for value in values:
            path = Path(value)
            if (not path.is_absolute() or path.is_reserved() or not path.is_file()
                    or path.resolve(strict=True) != path.absolute()):
                raise ValueError("请选择可读取的普通本地文件。")
            if path.stat().st_size > MAX_INPUT:
                raise ValueError("单个来源文件最大为 32 MiB。")
            if path not in paths:
                paths.append(path)
    except (OSError, TypeError, RuntimeError):
        raise ValueError("来源文件已移动或无法读取，请重新选择。") from None
    return tuple(paths)


def ordinary_since_agent(messages, current_id, redact):
    history, agent_turns = [], set()
    for item in messages:
        if item.get("id") == current_id:
            break
        meta = item.get("metadata") or {}
        if item.get("role") == "user" and (meta.get("agent_execution_started") or meta.get("execution_mode") == "agent"):
            history.clear()
            agent_turns.add(item.get("id"))
            continue
        if meta.get("reply_to") in agent_turns or meta.get("execution_mode") == "agent":
            continue
        if (item.get("source") not in {"user", "assistant"} or item.get("role") not in {"user", "assistant"}
                or meta.get("image_id") or meta.get("file_id") or meta.get("desktop_context")
                or meta.get("selection_context") or meta.get("proposal_choice")
                or meta.get("request_status", "complete") != "complete"):
            continue
        history.append({"role": item["role"], "content": redact(item["content"][:2000])})
    return history[-12:]


def expected_kind(explicit, task):
    if explicit in {"file", "text"}:
        return explicit
    # Scope the verb to its object. Reading a CSV or discussing an example produces a text reply.
    task = task.casefold()
    if re.search(r"(?:解释|说明|讲解|告诉我)(?:一下)?(?:如何|怎样|怎么)|(?:how (?:do i|to|can i))", task):
        return "auto"
    if re.search(r"(?:无需|不用|不要|不必|do not|don't)\s*(?:再)?\s*(?:生成|保存|导出|创建|create|save|export)", task):
        return "auto"
    if re.search(r"(?:生成|交付|导出|创建|保存为|另存为|输出为|create|generate|export|save|deliver)"
                 r"[^。！？\n.;]{0,50}(?:csv|xlsx?|docx?|pdf|pptx?|txt|json|md\b|文件|表格|报表|file\b|spreadsheet\b|report\b)", task):
        return "file"
    return "auto"


def category_totals(raw, *, summary=False):
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("CSV 超过核对范围。")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    rows = csv.reader(io.StringIO(text, newline=""), strict=True)
    header = [v.strip().casefold() for v in next(rows, [])]
    def column(aliases):
        found = [i for i, name in enumerate(header) if name in aliases]
        if len(found) != 1:
            raise ValueError("缺少唯一的类别或分钟数列。")
        return found[0]
    name_col = column({"类别", "分类", "category"})
    time_col = column({"分钟数", "分钟", "时长", "时长（分钟）", "时长(分钟)", "minutes"})
    totals, declared = Counter(), None
    for index, row in enumerate(rows):
        if not any(v.strip() for v in row):
            continue
        if index >= 20000 or len(row) != len(header):
            raise ValueError("CSV 行格式无效。")
        name, minutes = row[name_col].strip(), row[time_col].strip()
        if not name or len(name) > 80 or not re.fullmatch(r"[0-9]{1,8}", minutes):
            raise ValueError("类别或分钟数无效。")
        if name.casefold() in {"合计", "总计", "total"}:
            if declared is not None:
                raise ValueError("合计行重复。")
            declared = int(minutes)
        else:
            if summary and name in totals:
                raise ValueError("结果中类别重复。")
            totals[name] += int(minutes)
    if not 1 <= len(totals) <= 100 or declared is not None and declared != sum(totals.values()):
        raise ValueError("CSV 类别或合计无法核对。")
    return totals


@contextmanager
def staged_inputs(paths, workspace, verify):
    paths = selected_inputs(paths)
    if not paths:
        yield [], None, None
        return
    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".aura-input-", dir=root) as temporary:
        documents, totals = [], Counter() if verify else None
        for i, path in enumerate(paths):
            try:
                with path.open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT:
                        raise ValueError("输入文件发生变化，请重新选择。")
                    raw = stream.read(MAX_INPUT + 1)
                if len(raw) != info.st_size or path.resolve(strict=True) != path or not os.path.samestat(info, path.stat()):
                    raise ValueError("输入文件发生变化，请重新选择。")
                target = Path(temporary) / str(i) / path.name
                target.parent.mkdir()
                target.write_bytes(raw)
                target.chmod(stat.S_IREAD)
                documents.append({"path": str(target), "name": path.name, "size": len(raw),
                                  "sha256": hashlib.sha256(raw).hexdigest()})
                if verify:
                    totals.update(category_totals(raw))
            except (OSError, csv.Error, UnicodeError, ValueError):
                raise ValueError("来源文件无法读取或核对，请检查所选文件和 CSV 的类别、分钟数列。") from None
        yield documents, totals, Path(temporary)


def assess_delivery(expected, run, artifacts, failed, totals, verify, snapshot):
    if artifacts:
        available = "partial" if failed else "available"
    else:
        available = "missing" if expected == "file" or failed else "none"
    result = {"expected": expected, "run": run, "availability": available, "verification": "not_checked"}
    if verify:
        result["verification"] = "failed"
        csv_files = [item for item in artifacts if item["name"].casefold().endswith(".csv")]
        if totals and len(csv_files) == 1:
            try:
                reference = csv_files[0]["reference"]
                result["checked_reference"] = reference
                actual = category_totals(snapshot(reference)[1], summary=True)
                if dict(actual) == dict(totals):
                    result.update(verification="passed", verified_reference=reference,
                                  totals=[{"category": k, "minutes": v} for k, v in sorted(actual.items())],
                                  total_minutes=sum(actual.values()))
            except (OSError, ValueError, UnicodeError, csv.Error):
                pass
    return result
