"""Operator-owned inputs committed before search. Holdout results never enter the population."""

from datetime import date
import hashlib
import json
from pathlib import Path
import shutil
import stat


DEFAULT_TEE_START_K = 300.0
CABINET_GROUPS = (1, 2, 3, 4, 5)
PUBLISHED_LOAD_RECIPE = "lc-opt-v2-published"
PUBLISHED_STREAM_RECIPE = "lc-opt-v2-published-stream"
PUBLISHED_STREAM_STRIDE = 40


def tee_temperature(value):
    """The published FMU start is selectable alongside an explicit temperature in kelvin."""
    if value.lower() == "fmu":
        return None
    kelvin = float(value)
    if not 1 <= kelvin <= 10000:
        raise ValueError("三通初温超出 FMU 定义域 [1, 10000] K")
    return kelvin


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def freeze_copy(source, target):
    shutil.copyfile(source, target)
    target.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    return digest(target)


def commit_days(run, manifest, group, development):
    plan = []
    if manifest is None:
        return plan
    groups = (group,) if group is None or isinstance(group, int) else tuple(group)
    directory = run / "private_inputs"
    directory.mkdir()
    registration = directory / "manifest.json"
    freeze_copy(manifest, registration)
    spec = json.loads(registration.read_text(encoding="utf-8-sig"))
    used_dates = {date.fromisoformat(spec["development_date"])}
    used_data = {digest(development)}
    if not spec["days"]:
        raise ValueError("日期清单缺少留出日")
    for entry in spec["days"]:
        day = date.fromisoformat(entry["date"])
        source = entry["source"].strip()
        if not source or day in used_dates:
            raise ValueError("每个留出日需要独立日期和采集来源")
        target = directory / f"{day.isoformat()}.csv"
        h = freeze_copy(manifest.parent / entry["file"], target)
        if h in used_data:
            raise ValueError("留出输入重复或与开发输入相同")
        used_dates.add(day)
        used_data.add(h)
        plan.extend({"stage": "holdout-day", "group": number, "date": day.isoformat(), "source": source,
                     "development_date": spec["development_date"], "file": str(target), "sha256": h}
                    for number in groups)
    return plan
