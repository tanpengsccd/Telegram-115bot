# -*- coding: utf-8 -*-
"""Idempotent BackgroundScheduler lifecycle manager for background batch-retry jobs."""

from datetime import datetime
import threading
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

import init
from app.core.batch_task_retry import execute_batch_retry, recover_orphaned_pending_tasks

_scheduler_lock = threading.RLock()
_scheduler: Optional[BackgroundScheduler] = None
scheduler: Optional[BackgroundScheduler] = None


def reconcile_overwrite_recoveries_safe() -> None:
    """
    定期触发覆盖上传失败冷却期满后的恢复补偿（异常全隔离，绝不影响主调度）。
    """
    try:
        from app.web.services import reconcile_pending_overwrite_recoveries

        res = reconcile_pending_overwrite_recoveries()
        if isinstance(res, dict) and (res.get("resolved") or res.get("pending")):
            if getattr(init, "logger", None):
                init.logger.info(
                    f"🔄 覆盖上传恢复补偿巡检完成: checked={res.get('checked', 0)}, "
                    f"resolved={res.get('resolved', 0)}, pending={res.get('pending', 0)}"
                )
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.warn(f"⚠️ 覆盖上传恢复补偿巡检异常（已隔离）: {e}")


def run_scheduled_maintenance() -> None:
    """统一后台定时巡检周期：先执行覆盖上传恢复补偿，再执行批量任务重试与孤立 pending 恢复（彼此异常隔离）。"""
    reconcile_overwrite_recoveries_safe()
    try:
        execute_batch_retry()
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.warn(f"⚠️ 后台批量重试巡检异常（已隔离）: {e}")


# 定义任务列表：每 60 秒执行一次统一巡检（覆盖上传失败冷却期满恢复补偿 + 批量重试/孤立 pending 恢复）
tasks = [
    {"id": "batch_task_retry", "func": run_scheduled_maintenance, "interval": 60, "task_type": "interval"},
]


def _register_jobs(sched: BackgroundScheduler) -> None:
    for task in tasks:
        if sched.get_job(task["id"]):
            continue
        if task["task_type"] == "interval":
            sched.add_job(
                task["func"],
                IntervalTrigger(seconds=task["interval"]),
                id=task["id"],
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        elif task["task_type"] == "time":
            sched.add_job(
                task["func"],
                CronTrigger(hour=task["hour"], minute=task["minute"]),
                id=task["id"],
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )


def get_scheduler() -> BackgroundScheduler:
    """获取当前全局 BackgroundScheduler 实例（不存在时按锁懒创建）。"""
    global _scheduler, scheduler
    with _scheduler_lock:
        if _scheduler is None:
            _scheduler = BackgroundScheduler()
            scheduler = _scheduler
        return _scheduler


def start_scheduler() -> BackgroundScheduler:
    """幂等启动后台定时任务调度器（模块锁防并发重入与重复注册；首次启动非阻塞触发一次恢复补偿）。"""
    global _scheduler, scheduler
    started_fresh = False
    with _scheduler_lock:
        sched = get_scheduler()
        _register_jobs(sched)
        if not sched.running:
            sched.start()
            started_fresh = True
        scheduler = sched
    if started_fresh:
        threading.Thread(
            target=reconcile_overwrite_recoveries_safe,
            name="overwrite-recovery-startup",
            daemon=True,
        ).start()
    return sched


def shutdown_scheduler(wait: bool = True) -> None:
    """优雅关闭后台定时任务调度器并重置全局句柄，允许后续重新启动。"""
    global _scheduler, scheduler
    with _scheduler_lock:
        sched = _scheduler
        if sched is None:
            return
        try:
            if sched.running:
                sched.shutdown(wait=wait)
        finally:
            _scheduler = None
            scheduler = None


def run_scheduler() -> BackgroundScheduler:
    """向后兼容入口：等价于幂等调用 start_scheduler()。"""
    return start_scheduler()


def stop_all_scheduled_tasks() -> None:
    with _scheduler_lock:
        sched = _scheduler
        if sched is None:
            return
        for task in tasks:
            job = sched.get_job(task["id"])
            if job:
                sched.remove_job(task["id"])
                if getattr(init, "logger", None):
                    init.logger.info(f"任务 {task['id']} 已停止")
            elif getattr(init, "logger", None):
                init.logger.info(f"任务 {task['id']} 不存在")


def start_scheduler_in_thread() -> BackgroundScheduler:
    """向后兼容入口：BackgroundScheduler 自带后台线程，直接幂等启动。"""
    return start_scheduler()

