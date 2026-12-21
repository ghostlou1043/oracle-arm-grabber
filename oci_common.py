# -*- coding: utf-8 -*-
"""
Oracle Cloud 抢机 / 抢升配公共基础设施
====================================

集中维护与具体业务模式无关的通用能力：
  * 环境变量读取助手
  * 短连接 OCI ComputeClient 构造与关闭（避免 NAT 半开连接僵死）
  * 后台看门狗（Watchdog）
  * 幂等只读查询短退避重试
  * OCI ServiceError 错误分类（RETRY / FATAL）
  * 随机退避节奏与带看门狗心跳的休眠
  * 出口 IP 查询、等待实例 RUNNING、抓取公网 IP 与结果落盘
"""

import json
import logging
import os
import random
import sys
import threading
import time
import urllib.request

import oci

LOG = logging.getLogger("oracle-grabber")

# 尝试结果的分类
RETRY = "retry"   # 暂时性错误，继续重试
FATAL = "fatal"   # 配置/凭据/配额错误，立即停止


# ---------------------------------------------------------------------------
# 环境变量读取助手
# ---------------------------------------------------------------------------
def env_int(name, default):
    v = os.environ.get(name)
    if v is None or not str(v).strip():
        return int(default)
    return int(str(v).strip())


def env_float(name, default):
    v = os.environ.get(name)
    if v is None or not str(v).strip():
        return float(default)
    return float(str(v).strip())


def env_bool(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# OCI 客户端生命周期与看门狗
# ---------------------------------------------------------------------------
def client_timeout(cfg):
    return (min(30.0, float(cfg.request_timeout)), float(cfg.request_timeout))


def build_compute_client(cfg):
    return oci.core.ComputeClient(
        cfg.oci_config(),
        timeout=client_timeout(cfg),
        retry_strategy=oci.retry.NoneRetryStrategy(),
    )


def close_client(client):
    """关闭底层 requests.Session，避免复用 NAT 半开连接或泄漏 socket。"""
    try:
        session = getattr(getattr(client, "base_client", None), "session", None)
        if session is not None:
            session.close()
    except Exception:
        pass


class Watchdog:
    """后台看门狗：主流程长时间无进展（如 DNS/TLS/socket 底层卡死）时，
    主动以退出码 1 退出进程，交由 Docker restart: on-failure 自动重启恢复。"""

    def __init__(self, timeout_seconds):
        self.timeout = timeout_seconds
        self._last_beat = time.monotonic()
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._thread = None

    def beat(self):
        with self._lock:
            self._last_beat = time.monotonic()

    def start(self):
        if self.timeout <= 0:
            return
        self.beat()
        self._thread = threading.Thread(target=self._run, name="watchdog", daemon=True)
        self._thread.start()

    def stop(self):
        self._stopped.set()

    def _run(self):
        while not self._stopped.wait(15.0):
            with self._lock:
                idle = time.monotonic() - self._last_beat
            if idle >= self.timeout:
                LOG.error(
                    "看门狗触发：主流程已连续 %.0f 秒无响应（阈值 %d 秒，疑似底层网络连接僵死），"
                    "主动退出以交由容器自动重启",
                    idle,
                    self.timeout,
                )
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                except Exception:
                    pass
                os._exit(1)


# ---------------------------------------------------------------------------
# 幂等只读查询短退避重试
# ---------------------------------------------------------------------------
def is_retryable_readonly_error(e):
    """只读查询是否值得重试：4xx（除 429）多为配置/权限错误，立即失败；
    其余网络超时、连接异常、429、5xx 均可短退避重试。"""
    if isinstance(e, oci.exceptions.ServiceError):
        status = getattr(e, "status", None)
        return status == 429 or (status is not None and status >= 500)
    return True


def retry_readonly(action, fn, watchdog=None, max_attempts=4):
    """对幂等只读 API（发现 AD / 查询镜像 / 查询实例）做短退避重试，
    避免一次瞬时建连超时就导致整个容器退出重启。"""
    delays = (3, 6, 12, 24)
    for attempt in range(1, max_attempts + 1):
        if watchdog:
            watchdog.beat()
        try:
            res = fn()
            if watchdog:
                watchdog.beat()
            return res
        except Exception as e:
            if not is_retryable_readonly_error(e) or attempt >= max_attempts:
                raise
            delay = delays[min(attempt - 1, len(delays) - 1)]
            LOG.warning(
                "%s临时失败（第 %d/%d 次，%d 秒后换新连接重试）: %s",
                action, attempt, max_attempts, delay, e,
            )
            remaining = float(delay)
            while remaining > 0:
                if watchdog:
                    watchdog.beat()
                chunk = min(5.0, remaining)
                time.sleep(chunk)
                remaining -= chunk
            if watchdog:
                watchdog.beat()


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------
def classify_error(e):
    """返回 (RETRY|FATAL, 说明)。"""
    if isinstance(e, oci.exceptions.ServiceError):
        status = getattr(e, "status", None)
        code = getattr(e, "code", None)
        msg = (getattr(e, "message", None) or "").lower()

        # 没货：可能是 500 InternalError，也可能单独报 capacity
        if "capacity" in msg:
            return RETRY, (
                "Out of host capacity（暂无货，继续等）—— OCI 原始返回 "
                "code={} status={} message={}".format(
                    code, status, getattr(e, "message", None) or ""
                )
            )
        if status == 429:
            return RETRY, "HTTP 429 TooManyRequests（限流，稍后重试）"
        if status == 409:
            return RETRY, "资源状态冲突（HTTP 409 {}，稍后重试）: {}".format(
                code, getattr(e, "message", None) or ""
            )
        if status is not None and status >= 500:
            return RETRY, "服务端错误 {}: {}".format(code, e.message)

        # 其余 4xx 是请求本身有问题，重试一万次也没用
        if code == "LimitExceeded":
            return FATAL, (
                "配额已用满（LimitExceeded）：请降低目标 OCPU/内存，"
                "或检查并释放同区域已有的 A1 实例配额后再试"
            )
        if code == "NotAuthenticated":
            return FATAL, (
                "认证失败（NotAuthenticated）：检查 OCI 私钥、指纹、"
                "用户 OCID、region 是否匹配"
            )
        if code == "NotAuthorizedOrNotFound":
            return FATAL, (
                "资源不存在或无权访问（NotAuthorizedOrNotFound）："
                "检查 COMPARTMENT_ID / SUBNET_ID / IMAGE_ID / INSTANCE_ID 是否属于同一 region"
            )
        return FATAL, "请求错误 {}（HTTP {}）: {}".format(code, status, e.message)

    # 非 ServiceError：连接超时、网络抖动等，重试
    return RETRY, "异常（{}）: {}".format(type(e).__name__, e)


# ---------------------------------------------------------------------------
# 重试节奏、出口 IP 与收尾工具
# ---------------------------------------------------------------------------
def compute_sleep_seconds(cfg):
    base = random.uniform(cfg.retry_min_minutes, cfg.retry_max_minutes) * 60
    extra = 0.0
    if random.random() < cfg.extra_rest_probability:
        extra = random.uniform(
            cfg.extra_rest_min_minutes, cfg.extra_rest_max_minutes
        ) * 60
    return base, extra, base + extra


def sleep_with_heartbeat(cfg, total_seconds, base, extra, watchdog=None):
    LOG.info(
        "休息 %.1f 分钟（基础 %.1f + 额外 %.1f）后重试",
        total_seconds / 60,
        base / 60,
        extra / 60,
    )
    remaining = total_seconds
    elapsed = 0
    next_heartbeat = 5 * 60
    while remaining > 0:
        if watchdog:
            watchdog.beat()
        chunk = min(60.0, remaining)
        time.sleep(chunk)
        elapsed += chunk
        remaining -= chunk
        if watchdog:
            watchdog.beat()
        if elapsed >= next_heartbeat and remaining > 0:
            LOG.info(
                "等待中：已过 %d 分钟，还剩约 %.1f 分钟",
                int(elapsed // 60),
                remaining / 60,
            )
            next_heartbeat += 5 * 60


def get_egress_info(cfg):
    """尽力查询容器出口 IP 及其地理位置（失败不影响主流程）。"""
    url = cfg.egress_ip_url
    if not url:
        return "未启用（EGRESS_IP_URL 为空）"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=cfg.egress_ip_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return "获取失败（{}）".format(type(e).__name__)

    ip = data.get("ip")
    if not isinstance(ip, str) or not ip:
        return "获取失败（响应缺少 ip 字段）"
    loc = ", ".join(
        [p for p in (data.get("city"), data.get("region"), data.get("country")) if p]
    )
    return "{}（{}）".format(ip, loc) if loc else ip


def fetch_public_ip(cfg, compute, instance_id):
    vn = None
    try:
        vn = oci.core.VirtualNetworkClient(
            cfg.oci_config(),
            timeout=client_timeout(cfg),
        )
        attachments = compute.list_vnic_attachments(
            cfg.compartment_id, instance_id=instance_id
        ).data
        for att in attachments:
            vnic = vn.get_vnic(att.vnic_id).data
            if getattr(vnic, "public_ip", None):
                return vnic.public_ip
    except Exception as e:  # 拿不到 IP 不算失败
        LOG.warning("获取公网 IP 失败（不影响实例状态）: %s", e)
    finally:
        if vn is not None:
            close_client(vn)
    return None


def wait_for_running(cfg, compute, instance_id):
    try:
        get_resp = compute.get_instance(instance_id)
        oci.wait_until(
            compute,
            get_resp,
            "lifecycle_state",
            "RUNNING",
            max_interval_seconds=15,
            max_wait_seconds=cfg.wait_running_timeout,
        )
        return compute.get_instance(instance_id).data
    except oci.exceptions.MaximumWaitTimeExceeded:
        LOG.warning("等待实例 RUNNING 超时，实例已创建，请稍后在控制台查看")
        return None
    except Exception as e:
        LOG.warning("等待实例 RUNNING 出错（实例已创建）: %s", e)
        return None


def write_result(cfg, data):
    if not cfg.result_file:
        return
    try:
        directory = os.path.dirname(cfg.result_file)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(cfg.result_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        LOG.info("结果已写入 %s", cfg.result_file)
    except OSError as e:
        LOG.warning("写入结果文件失败: %s", e)
