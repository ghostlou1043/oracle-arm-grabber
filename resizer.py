# -*- coding: utf-8 -*-
"""
Oracle Cloud 抢升配模式（MODE=resize）
====================================

针对已抢到的 Flex 实例（如 1C1G 的 VM.Standard.A1.Flex），
在宿主机容量紧张的区域循环调用 OCI update_instance，安全升配到目标规格（如 3C22G）。

支持两种策略：
  * 直达模式（RESIZE_STEPS 留空）：只盯目标 OCPUS / MEMORY_GB，成功一次仅重启一次；
  * 阶梯爬坡模式（配置 RESIZE_STEPS，如 2:12,2:16,3:22）：每轮按资源从大到小轮换
    高于当前配置的候选档位；若中间档先有货，重启确认后抬升基线并继续冲向最终目标。
"""

import math
import time
import uuid
from collections import namedtuple

import oci
from oci.core.models import (
    UpdateInstanceDetails,
    UpdateInstanceShapeConfigDetails,
)

from oci_common import (
    FATAL,
    LOG,
    RETRY,
    build_compute_client,
    classify_error,
    close_client,
    compute_sleep_seconds,
    fetch_public_ip,
    get_egress_info,
    retry_readonly,
    sleep_with_heartbeat,
    write_result,
)

# 一档升配规格：OCPU 数 / 内存（GB）
ResizeSpec = namedtuple("ResizeSpec", "ocpus memory_gb")

_EPS = 1e-6

# OCI 实例处于以下过渡态时不发送新的 update_instance
_TRANSITIONAL_STATES = frozenset((
    "PROVISIONING",
    "STARTING",
    "STOPPING",
    "MOVING",
    "CREATING_IMAGE",
))
_TERMINAL_STATES = frozenset(("TERMINATED", "TERMINATING"))


# ---------------------------------------------------------------------------
# 规格解析、比较与校验
# ---------------------------------------------------------------------------
def format_resize_spec(spec):
    """把升配规格格式化为易读的 3C/22G 形式。"""
    return "{}C/{}G".format("%g" % spec.ocpus, "%g" % spec.memory_gb)


def spec_ge(a, b):
    return a.ocpus + _EPS >= b.ocpus and a.memory_gb + _EPS >= b.memory_gb


def spec_gt(a, b):
    return spec_ge(a, b) and (
        a.ocpus > b.ocpus + _EPS or a.memory_gb > b.memory_gb + _EPS
    )


def parse_resize_steps(raw):
    """解析 RESIZE_STEPS，格式为 OCPU:内存GB，逗号分隔（如 2:12,2:16,3:22）。

    要求列表中存在唯一最高目标档位（能同时支配所有档位的 OCPU 与内存），
    返回去重并按资源从大到小排序的 ResizeSpec 列表（索引 0 即最终目标）。
    """
    specs = []
    seen = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [p.strip() for p in chunk.split(":")]
        if len(parts) != 2:
            raise ValueError(
                "RESIZE_STEPS 条目 '{}' 格式错误，"
                "应为 OCPU:内存GB（例如 2:12,3:22）".format(chunk)
            )
        try:
            ocpus = float(parts[0])
            memory_gb = float(parts[1])
        except ValueError:
            raise ValueError(
                "RESIZE_STEPS 条目 '{}' 含非数字内容，"
                "应为 OCPU:内存GB（例如 2:12,3:22）".format(chunk)
            )
        if not (math.isfinite(ocpus) and math.isfinite(memory_gb)):
            raise ValueError("RESIZE_STEPS 条目 '{}' 的数值无效".format(chunk))
        if ocpus <= 0 or memory_gb <= 0:
            raise ValueError("RESIZE_STEPS 条目 '{}' 的数值必须大于 0".format(chunk))
        key = (round(ocpus, 6), round(memory_gb, 6))
        if key not in seen:
            seen.add(key)
            specs.append(ResizeSpec(ocpus, memory_gb))

    if not specs:
        raise ValueError(
            "RESIZE_STEPS 已设置但没有有效条目，例如：RESIZE_STEPS=2:12,2:16,3:22"
        )

    max_ocpus = max(s.ocpus for s in specs)
    max_mem = max(s.memory_gb for s in specs)
    has_top = any(
        abs(s.ocpus - max_ocpus) <= _EPS and abs(s.memory_gb - max_mem) <= _EPS
        for s in specs
    )
    if not has_top:
        raise ValueError(
            "RESIZE_STEPS 中不存在同时覆盖最高 OCPU（%g）与最高内存（%g GB）的最终目标档位，"
            "请检查配置避免终点歧义" % (max_ocpus, max_mem)
        )

    # 从大到小排序：第 0 项即唯一最终目标
    specs.sort(key=lambda s: (s.ocpus, s.memory_gb), reverse=True)
    return specs


def validate_flex_spec_ratio(shape, specs):
    """对已知 Flex 机型做 OCPU/内存比例预检，提前拦截必然报 400 的规格。"""
    shape_lower = (shape or "").lower()
    if shape_lower == "vm.standard.a1.flex":
        for spec in specs:
            ratio = spec.memory_gb / spec.ocpus
            if ratio < 1.0 - _EPS or ratio > 64.0 + _EPS:
                raise ValueError(
                    "规格 {} 不符合 VM.Standard.A1.Flex 内存比例要求"
                    "（每 OCPU 需 1~64 GB，当前 {:.2f} GB/OCPU）".format(
                        format_resize_spec(spec), ratio
                    )
                )


def candidate_steps(all_steps, current, shape=None):
    """基于当前规格生成本轮候选阶梯（每轮从大到小轮换，严格不降配）：
    若某档的 OCPU 或内存低于 current，会自动按 current 向上保底（clamp），
    例如当前 3C/3G、配置 1:6,2:12,3:22 时，会自动生成 3C/22G → 3C/12G → 3C/6G。
    """
    result = []
    seen = set()
    for s in all_steps:
        eff = ResizeSpec(max(s.ocpus, current.ocpus), max(s.memory_gb, current.memory_gb))
        if not spec_gt(eff, current):
            continue
        if shape:
            try:
                validate_flex_spec_ratio(shape, [eff])
            except ValueError:
                continue
        key = (round(eff.ocpus, 6), round(eff.memory_gb, 6))
        if key not in seen:
            seen.add(key)
            result.append(eff)
    result.sort(key=lambda s: (s.ocpus, s.memory_gb), reverse=True)
    return result


def _extract_spec(inst):
    sc = getattr(inst, "shape_config", None)
    if sc is None or sc.ocpus is None or sc.memory_in_gbs is None:
        raise RuntimeError(
            "实例 {} 未返回有效的 shape_config（ocpus / memory_in_gbs），无法执行 Flex 升配".format(
                getattr(inst, "id", "")
            )
        )
    return ResizeSpec(float(sc.ocpus), float(sc.memory_in_gbs))


# ---------------------------------------------------------------------------
# OCI 实例查询、升配调用与重启确认
# ---------------------------------------------------------------------------
def fetch_instance_with_etag(cfg, watchdog=None, with_retry=True):
    """使用新鲜连接查询目标实例，返回 (Instance, etag)。"""
    def _fetch():
        client = build_compute_client(cfg)
        try:
            resp = client.get_instance(cfg.instance_id)
            etag = None
            headers = getattr(resp, "headers", None)
            if headers:
                etag = headers.get("etag") or headers.get("ETag")
            return resp.data, etag
        finally:
            close_client(client)

    if with_retry:
        return retry_readonly("查询目标实例", _fetch, watchdog=watchdog)
    if watchdog:
        watchdog.beat()
    res = _fetch()
    if watchdog:
        watchdog.beat()
    return res


def _call_update_instance(cfg, shape, target, token, etag, watchdog=None):
    if watchdog:
        watchdog.beat()
    client = build_compute_client(cfg)
    try:
        details = UpdateInstanceDetails(
            shape=shape,
            shape_config=UpdateInstanceShapeConfigDetails(
                ocpus=target.ocpus,
                memory_in_gbs=target.memory_gb,
            ),
            update_operation_constraint="ALLOW_DOWNTIME",
        )
        kwargs = {"opc_retry_token": token}
        if etag:
            kwargs["if_match"] = etag
        return client.update_instance(cfg.instance_id, details, **kwargs)
    finally:
        close_client(client)


def attempt_resize(cfg, shape, target, etag, cur_spec, watchdog=None):
    """执行一次升配尝试（短连接 + opc-retry-token + if-match）。

    返回 ("success"|"accepted"|"retry"|"fatal", payload)。
    """
    token = str(uuid.uuid4())
    try:
        resp = _call_update_instance(cfg, shape, target, token, etag, watchdog=watchdog)
        return "success", resp
    except oci.exceptions.ServiceError as e:
        return classify_error(e)
    except Exception as e:
        # 网络异常：先查一次实例状态再决定是否重发，避免上次其实已受理却重复请求
        LOG.warning("升配请求网络异常（%s），先核查实例状态再决定是否重发", e)
        try:
            live_inst, _ = fetch_instance_with_etag(cfg, watchdog=watchdog, with_retry=False)
            live_state = getattr(live_inst, "lifecycle_state", None)
            live_spec = _extract_spec(live_inst)
            if live_state in _TRANSITIONAL_STATES or spec_ge(live_spec, target):
                LOG.info(
                    "核查发现实例已进入变更/目标状态（state=%s, 规格=%s），视为已受理",
                    live_state, format_resize_spec(live_spec),
                )
                return "accepted", live_inst
            if spec_gt(live_spec, cur_spec):
                return "accepted", live_inst
        except Exception as check_err:
            LOG.warning("网络异常后核查实例状态失败（%s），尝试用同一 token 重发一次", check_err)

        try:
            resp = _call_update_instance(cfg, shape, target, token, etag, watchdog=watchdog)
            return "success", resp
        except oci.exceptions.ServiceError as e2:
            return classify_error(e2)
        except Exception as e2:
            return RETRY, "重发后仍异常（{}）: {}".format(type(e2).__name__, e2)


def wait_for_resize_complete(cfg, target, was_stopped, watchdog=None):
    """等待升配生效并恢复到预期状态，期间持续喂看门狗。

    返回 (ok: bool, inst: Instance|None, reason: str)。
    注意：OCI 改配 RUNNING 实例时会经历 RUNNING -> STOPPING -> STOPPED -> STARTING -> RUNNING，
    因此中途看到 STOPPED 属于正常重启过程，只有超时后仍停在 STOPPED 才判定异常。
    """
    deadline = time.monotonic() + max(30, cfg.wait_running_timeout)
    last_inst = None
    last_state = None
    saw_transition = False

    while True:
        if watchdog:
            watchdog.beat()
        try:
            inst, _ = fetch_instance_with_etag(cfg, watchdog=watchdog, with_retry=False)
            last_inst = inst
            state = getattr(inst, "lifecycle_state", None)
            live_spec = _extract_spec(inst)
            if state != last_state:
                LOG.info(
                    "等待升配完成：实例状态=%s，当前规格=%s（目标 %s）",
                    state, format_resize_spec(live_spec), format_resize_spec(target),
                )
                last_state = state

            if state in _TERMINAL_STATES:
                return False, inst, "实例进入终止状态（{}）".format(state)

            if state in _TRANSITIONAL_STATES:
                saw_transition = True

            if was_stopped:
                if state == "STOPPED" and spec_ge(live_spec, target):
                    return True, inst, "停机实例升配已生效"
            else:
                if state == "RUNNING" and spec_ge(live_spec, target):
                    return True, inst, "实例已完成重启且规格已生效"
        except Exception as e:
            LOG.warning("轮询升配状态临时失败（稍后继续）: %s", e)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_sec = min(15.0, remaining)
        time.sleep(sleep_sec)

    if last_inst is not None:
        state = getattr(last_inst, "lifecycle_state", None)
        try:
            spec_str = format_resize_spec(_extract_spec(last_inst))
        except Exception:
            spec_str = "未知"
        if state == "STOPPED" and not was_stopped:
            return (
                False,
                last_inst,
                "等待重启超时且实例停留在 STOPPED 状态（属性规格 {}），"
                "可能因目标容错域重启分配容量失败，请立即登录 OCI 控制台检查！".format(spec_str),
            )
        return (
            False,
            last_inst,
            "等待升配生效超时（最后状态={}，规格={}，是否经历过渡态={}）".format(
                state, spec_str, saw_transition
            ),
        )
    return False, None, "等待升配生效超时且无法读取实例状态"


# ---------------------------------------------------------------------------
# Banner 与结果落盘
# ---------------------------------------------------------------------------
def print_resize_banner(cfg, inst, cur_spec, steps, egress):
    final_target = steps[0]
    LOG.info("=" * 60)
    LOG.info("Oracle Cloud 抢升配脚本启动（Oracle ARM resizer）")
    LOG.info("区域（region）: %s", cfg.region)
    LOG.info("实例名（display_name）: %s", getattr(inst, "display_name", "") or "(未命名)")
    LOG.info("实例 OCID（instance_id）: %s", cfg.instance_id)
    LOG.info(
        "位置（AD / FD）: %s / %s",
        getattr(inst, "availability_domain", "未知"),
        getattr(inst, "fault_domain", "未知"),
    )
    LOG.info(
        "机型（shape）: %s | 当前状态: %s",
        getattr(inst, "shape", "未知"),
        getattr(inst, "lifecycle_state", "未知"),
    )
    shape = getattr(inst, "shape", "") or ""
    LOG.info("当前规格（current）: %s", format_resize_spec(cur_spec))
    if len(steps) > 1:
        effective = candidate_steps(steps, cur_spec, shape=shape)
        LOG.info("最终目标（target）: %s", format_resize_spec(final_target))
        if effective != steps:
            LOG.info(
                "原始阶梯（RESIZE_STEPS）: %s",
                ", ".join(format_resize_spec(s) for s in steps),
            )
            LOG.info(
                "实际生效阶梯（低维度已按当前规格向上保底不降配，从大到小轮换）: %s",
                " → ".join(format_resize_spec(s) for s in effective),
            )
        else:
            LOG.info(
                "阶梯爬坡顺序（每轮从大到小轮换）: %s",
                " → ".join(format_resize_spec(s) for s in effective),
            )
    else:
        LOG.info("目标规格（target，直达模式）: %s", format_resize_spec(final_target))
    LOG.info(
        "允许停机状态升配（allow stopped）: %s",
        "是" if cfg.allow_resize_when_stopped else "否（安全保护）",
    )
    LOG.info("容器出口 IP（egress IP）: %s", egress)
    LOG.info(
        "基础重试间隔（retry interval）: %.0f ~ %.0f 分钟",
        cfg.retry_min_minutes, cfg.retry_max_minutes,
    )
    LOG.info(
        "额外休息（extra rest）: %.0f%% 概率额外 %.0f ~ %.0f 分钟",
        cfg.extra_rest_probability * 100,
        cfg.extra_rest_min_minutes,
        cfg.extra_rest_max_minutes,
    )
    LOG.info(
        "致命错误容忍（fatal retries）: 连续 %d 次（0=立即停止）",
        cfg.fatal_max_retries,
    )
    LOG.info(
        "单次请求超时（request timeout）: %d 秒 | 看门狗（watchdog）: %s",
        cfg.request_timeout,
        "{} 秒".format(cfg.watchdog_timeout) if cfg.watchdog_timeout else "已禁用",
    )
    LOG.info("=" * 60)


def _save_resize_result(cfg, inst, initial_spec, cur_spec, final_target, history, status, public_ip):
    data = {
        "mode": "resize",
        "status": status,
        "display_name": getattr(inst, "display_name", ""),
        "instance_id": cfg.instance_id,
        "availability_domain": getattr(inst, "availability_domain", ""),
        "fault_domain": getattr(inst, "fault_domain", ""),
        "shape": getattr(inst, "shape", ""),
        "initial_ocpus": initial_spec.ocpus,
        "initial_memory_gb": initial_spec.memory_gb,
        "ocpus": cur_spec.ocpus,
        "memory_gb": cur_spec.memory_gb,
        "target_ocpus": final_target.ocpus,
        "target_memory_gb": final_target.memory_gb,
        "lifecycle_state": getattr(inst, "lifecycle_state", ""),
        "public_ip": public_ip,
        "region": cfg.region,
        "steps_completed": history,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    write_result(cfg, data)


# ---------------------------------------------------------------------------
# 抢升配主循环
# ---------------------------------------------------------------------------
def run_resize(cfg, watchdog):
    """MODE=resize 主入口，返回进程退出码。"""
    watchdog.beat()
    try:
        inst, _ = fetch_instance_with_etag(cfg, watchdog=watchdog, with_retry=True)
    except Exception as e:
        LOG.error("启动预检失败，无法获取目标实例 %s：%s", cfg.instance_id, e)
        return 2

    # 实例实际所在区间优先用于后续查询 VNIC / 公网 IP
    inst_compartment = getattr(inst, "compartment_id", None)
    if inst_compartment:
        cfg.compartment_id = inst_compartment

    state = getattr(inst, "lifecycle_state", None)
    if state in _TERMINAL_STATES:
        LOG.error("目标实例已处于终止状态（%s），无法升配", state)
        return 2

    shape = getattr(inst, "shape", "") or ""
    if "flex" not in shape.lower():
        LOG.error("目标实例机型为 %s，不是 Flex 机型，不支持在线修改 OCPU/内存", shape)
        return 2

    try:
        cur_spec = _extract_spec(inst)
        validate_flex_spec_ratio(shape, cfg.resize_steps)
    except (RuntimeError, ValueError) as e:
        LOG.error("升配规格预检失败：%s", e)
        return 2

    steps = cfg.resize_steps
    final_target = steps[0]

    # 启动安全护栏：已达标则直接 0 退出；目标任一维度低于当前则禁止降配
    if spec_ge(cur_spec, final_target):
        LOG.info(
            "目标实例当前规格已为 %s，已达到或超过最终目标 %s，无需升配，正常退出",
            format_resize_spec(cur_spec), format_resize_spec(final_target),
        )
        return 0

    if final_target.ocpus + _EPS < cur_spec.ocpus or final_target.memory_gb + _EPS < cur_spec.memory_gb:
        LOG.error(
            "安全保护拦截：最终目标 %s 在 OCPU 或内存维度低于实例当前规格 %s（禁止降配）",
            format_resize_spec(final_target), format_resize_spec(cur_spec),
        )
        return 2

    watchdog.beat()
    egress = get_egress_info(cfg)
    print_resize_banner(cfg, inst, cur_spec, steps, egress)

    if cfg.dry_run:
        LOG.info("DRY_RUN 模式：升配配置与目标实例预检通过，未修改实例，退出")
        return 0

    initial_spec = cur_spec
    history = []
    attempt = 0
    step_index = 0
    prev_candidates_key = None
    fatal_streak = 0

    try:
        while True:
            watchdog.beat()
            try:
                live_inst, etag = fetch_instance_with_etag(cfg, watchdog=watchdog, with_retry=False)
                live_state = getattr(live_inst, "lifecycle_state", None)
                live_spec = _extract_spec(live_inst)
            except Exception as e:
                kind, msg = classify_error(e)
                if kind == FATAL:
                    fatal_streak += 1
                    if cfg.fatal_max_retries and fatal_streak <= cfg.fatal_max_retries:
                        LOG.warning(
                            "查询实例状态遇到致命类错误（连续第 %d/%d 次，继续重试）：%s",
                            fatal_streak, cfg.fatal_max_retries, msg,
                        )
                        base, extra, total = compute_sleep_seconds(cfg)
                        sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                        continue
                    LOG.error("致命错误连续 %d 次，停止重试：%s", fatal_streak, msg)
                    return 2
                fatal_streak = 0
                LOG.warning("查询实例状态临时失败：%s", msg)
                base, extra, total = compute_sleep_seconds(cfg)
                sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                continue

            if live_state in _TERMINAL_STATES:
                LOG.error("实例已进入终止状态（%s），停止升配", live_state)
                return 2

            # 若后台或人工操作已经达成最终目标，直接进入收尾
            if spec_ge(live_spec, final_target):
                if live_state in _TRANSITIONAL_STATES:
                    LOG.info(
                        "检测到实例规格已达最终目标 %s，等待实例恢复 RUNNING ...",
                        format_resize_spec(live_spec),
                    )
                    _, live_inst, _ = wait_for_resize_complete(
                        cfg, final_target, was_stopped=False, watchdog=watchdog
                    )
                    if live_inst is not None:
                        live_spec = _extract_spec(live_inst)
                return _finish_resize(
                    cfg, live_inst or inst, initial_spec, live_spec, final_target, history, watchdog
                )

            # 若检测到规格已被抬升（如上次超时但中间档其实生效了），自动同步基线
            if spec_gt(live_spec, cur_spec):
                LOG.info(
                    "检测到实例规格已从 %s 提升至 %s，更新当前基线并继续向 %s 冲刺",
                    format_resize_spec(cur_spec),
                    format_resize_spec(live_spec),
                    format_resize_spec(final_target),
                )
                cur_spec = live_spec
                step_index = 0
                prev_candidates_key = None

            if live_state in _TRANSITIONAL_STATES:
                fatal_streak = 0
                LOG.info("实例当前处于过渡状态（%s），本轮跳过升配请求，稍后再查", live_state)
                base, extra, total = compute_sleep_seconds(cfg)
                sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                continue

            if live_state == "STOPPED" and not cfg.allow_resize_when_stopped:
                fatal_streak = 0
                LOG.warning(
                    "实例当前处于 STOPPED 状态（规格 %s），出于安全保护暂不执行升配；"
                    "请检查实例是否异常停机，若确认要对停机实例升配请设置 ALLOW_RESIZE_WHEN_STOPPED=1",
                    format_resize_spec(live_spec),
                )
                base, extra, total = compute_sleep_seconds(cfg)
                sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                continue

            # 按当前基线向上保底生成候选档位（从大到小排序，严格不降配）
            candidates = candidate_steps(steps, cur_spec, shape=shape)
            if not candidates:
                return _finish_resize(
                    cfg, live_inst, initial_spec, cur_spec, final_target, history, watchdog
                )

            candidates_key = tuple(candidates)
            if candidates_key != prev_candidates_key:
                step_index = 0
                prev_candidates_key = candidates_key

            target = candidates[step_index % len(candidates)]
            step_index += 1
            attempt += 1

            if len(candidates) > 1:
                LOG.info(
                    "第 %d 次升配尝试（当前 %s → 尝试 %s，最终目标 %s）...",
                    attempt,
                    format_resize_spec(cur_spec),
                    format_resize_spec(target),
                    format_resize_spec(final_target),
                )
            else:
                LOG.info(
                    "第 %d 次升配尝试（当前 %s → 目标 %s）...",
                    attempt,
                    format_resize_spec(cur_spec),
                    format_resize_spec(target),
                )

            kind, payload = attempt_resize(
                cfg, shape, target, etag, cur_spec, watchdog=watchdog
            )
            watchdog.beat()

            if kind in ("success", "accepted"):
                fatal_streak = 0
                LOG.info(
                    "升配请求已被 OCI 受理（%s → %s），开始等待实例重启并核对新规格...",
                    format_resize_spec(cur_spec),
                    format_resize_spec(target),
                )
                ok, confirmed_inst, reason = wait_for_resize_complete(
                    cfg,
                    target,
                    was_stopped=(live_state == "STOPPED"),
                    watchdog=watchdog,
                )
                if not ok:
                    LOG.error("升配确认未通过：%s", reason)
                    # 若卡在 STOPPED 等异常状态，下轮循环会在安全护栏处告警等待人工处理
                    base, extra, total = compute_sleep_seconds(cfg)
                    sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                    continue

                confirmed_spec = _extract_spec(confirmed_inst)
                history.append({
                    "attempt": attempt,
                    "from": format_resize_spec(cur_spec),
                    "to": format_resize_spec(confirmed_spec),
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                })
                LOG.info(
                    "本轮升配确认成功！规格已从 %s 升级到 %s（状态 %s）",
                    format_resize_spec(cur_spec),
                    format_resize_spec(confirmed_spec),
                    getattr(confirmed_inst, "lifecycle_state", "未知"),
                )
                cur_spec = confirmed_spec
                inst = confirmed_inst

                if spec_ge(cur_spec, final_target):
                    return _finish_resize(
                        cfg, confirmed_inst, initial_spec, cur_spec, final_target, history, watchdog
                    )

                # 中间档位成功：记录阶段进度，重置档位索引从最高目标重新冲刺
                post_client = build_compute_client(cfg)
                try:
                    public_ip = fetch_public_ip(cfg, post_client, cfg.instance_id)
                finally:
                    close_client(post_client)
                _save_resize_result(
                    cfg, confirmed_inst, initial_spec, cur_spec, final_target,
                    history, status="in_progress", public_ip=public_ip,
                )
                step_index = 0
                prev_candidates_key = None
                LOG.info(
                    "阶段目标已达成（当前 %s），继续向最终目标 %s 爬坡...",
                    format_resize_spec(cur_spec),
                    format_resize_spec(final_target),
                )
                base, extra, total = compute_sleep_seconds(cfg)
                sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                continue

            if kind == FATAL:
                fatal_streak += 1
                if cfg.fatal_max_retries and fatal_streak <= cfg.fatal_max_retries:
                    LOG.warning(
                        "致命类错误（连续第 %d/%d 次，继续重试）：%s",
                        fatal_streak, cfg.fatal_max_retries, payload,
                    )
                    base, extra, total = compute_sleep_seconds(cfg)
                    sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                    continue
                LOG.error("致命错误连续 %d 次，停止重试：%s", fatal_streak, payload)
                return 2

            fatal_streak = 0
            LOG.warning("升配尝试失败：%s", payload)
            base, extra, total = compute_sleep_seconds(cfg)
            sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)

    except KeyboardInterrupt:
        LOG.warning("收到中断信号，退出")
        return 130


def _finish_resize(cfg, inst, initial_spec, cur_spec, final_target, history, watchdog):
    watchdog.stop()
    post_client = build_compute_client(cfg)
    try:
        public_ip = fetch_public_ip(cfg, post_client, cfg.instance_id)
    finally:
        close_client(post_client)

    _save_resize_result(
        cfg, inst, initial_spec, cur_spec, final_target,
        history, status="completed", public_ip=public_ip,
    )

    LOG.info("=" * 60)
    LOG.info("完成：实例已升配至最终目标")
    LOG.info(
        "规格变化: %s → %s（%s，可用域 %s）",
        format_resize_spec(initial_spec),
        format_resize_spec(cur_spec),
        getattr(inst, "shape", ""),
        getattr(inst, "availability_domain", ""),
    )
    if len(history) > 1:
        LOG.info(
            "爬坡路径: %s",
            " → ".join([history[0]["from"]] + [h["to"] for h in history]),
        )
    if public_ip:
        LOG.info("公网 IP: %s", public_ip)
    LOG.info("实例 OCID: %s", cfg.instance_id)
    LOG.info("控制台: https://cloud.oracle.com/compute/instances/%s", cfg.instance_id)
    LOG.info("=" * 60)
    return 0
