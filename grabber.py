#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Oracle Cloud 抢机 / 抢升配脚本（统一入口）
========================================

支持两种主模式（通过环境变量 MODE 切换）：
  * MODE=launch（默认）：反复尝试创建 Always Free 实例，抢到即停；
    - 多可用域（AD）轮询 + SPEC_ROTATION 多档规格错位轮换；
    - IMAGE_ID 留空时自动选择最新 ARM 镜像，也支持 LIST_IMAGES=1 列出可选镜像。
  * MODE=resize：对已抢到的 Flex 实例循环调用 update_instance 抢升配；
    - 支持直达目标规格（OCPUS / MEMORY_GB）或 RESIZE_STEPS 阶梯爬坡（每轮从大到小轮换）；
    - 内置防降配保护、状态机守护、重启确认与看门狗心跳。

通用能力（短连接防僵死、后台看门狗、随机退避、错误分类、落盘）见 oci_common.py；
抢升配核心逻辑见 resizer.py；所有配置项见 .env.example。
"""

import logging
import math
import os
import sys
import time
import uuid
from collections import namedtuple

import oci
from oci.core.models import (
    CreateVnicDetails,
    InstanceSourceViaImageDetails,
    LaunchInstanceDetails,
    LaunchInstanceShapeConfigDetails,
)

from oci_common import (
    FATAL,
    LOG,
    RETRY,
    Watchdog,
    build_compute_client,
    classify_error,
    client_timeout,
    close_client,
    compute_sleep_seconds,
    env_bool,
    env_float,
    env_int,
    fetch_public_ip,
    get_egress_info,
    retry_readonly,
    sleep_with_heartbeat,
    wait_for_running,
    write_result,
)
from resizer import ResizeSpec, parse_resize_steps, run_resize

# 一档新机实例规格：OCPU 数 / 内存（GB）/ 引导盘（GB）
Spec = namedtuple("Spec", "ocpus memory_gb boot_volume_gb")


# ---------------------------------------------------------------------------
# 规格解析与配置读取（全部来自环境变量）
# ---------------------------------------------------------------------------
def parse_spec_rotation(raw):
    """解析 SPEC_ROTATION，格式为 OCPU:内存GB:引导盘GB，逗号分隔。

    例：1:6:50,2:12:50,4:24:100
    """
    specs = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [p.strip() for p in chunk.split(":")]
        if len(parts) != 3:
            raise ValueError(
                "SPEC_ROTATION 条目 '{}' 格式错误，"
                "应为 OCPU:内存GB:引导盘GB（例如 1:6:50）".format(chunk)
            )
        try:
            ocpus = float(parts[0])
            memory_gb = float(parts[1])
            boot_volume_gb = int(parts[2])
        except ValueError:
            raise ValueError(
                "SPEC_ROTATION 条目 '{}' 含非数字内容，"
                "应为 OCPU:内存GB:引导盘GB（例如 1:6:50）".format(chunk)
            )
        if not (math.isfinite(ocpus) and math.isfinite(memory_gb)):
            raise ValueError("SPEC_ROTATION 条目 '{}' 的数值无效".format(chunk))
        if ocpus <= 0 or memory_gb <= 0 or boot_volume_gb <= 0:
            raise ValueError(
                "SPEC_ROTATION 条目 '{}' 的数值必须大于 0".format(chunk)
            )
        specs.append(Spec(ocpus, memory_gb, boot_volume_gb))
    if not specs:
        raise ValueError(
            "SPEC_ROTATION 已设置但没有有效条目，"
            "例如：SPEC_ROTATION=1:6:50,2:12:50,4:24:100"
        )
    return specs


def format_spec(spec):
    """把一档规格格式化成便于阅读的 1C/6G/50G 形式。"""
    return "{}C/{}G/{}G".format(
        "%g" % spec.ocpus,
        "%g" % spec.memory_gb,
        "%g" % spec.boot_volume_gb,
    )


class Config:
    def __init__(self):
        # --- 运行模式 ---
        # launch（默认）= 抢新机；resize = 已有 Flex 实例抢升配
        self.mode = (os.environ.get("MODE", "launch") or "launch").strip().lower()

        # --- 重试节奏 ---
        self.retry_min_minutes = env_float("RETRY_MIN_MINUTES", 8)
        self.retry_max_minutes = env_float("RETRY_MAX_MINUTES", 13)
        self.extra_rest_probability = env_float("EXTRA_REST_PROBABILITY", 0.10)
        self.extra_rest_min_minutes = env_float("EXTRA_REST_MIN_MINUTES", 15)
        self.extra_rest_max_minutes = env_float("EXTRA_REST_MAX_MINUTES", 45)

        # --- OCI 凭据（私钥走文件挂载，其余走环境变量） ---
        self.tenancy = os.environ.get("OCI_TENANCY", "").strip()
        self.user = os.environ.get("OCI_USER", "").strip()
        self.fingerprint = os.environ.get("OCI_FINGERPRINT", "").strip()
        self.key_file = os.environ.get("OCI_KEY_FILE", "").strip()
        self.region = os.environ.get("OCI_REGION", "").strip()

        # --- 实例参数（launch 与 resize 共用 OCPUS / MEMORY_GB） ---
        self.compartment_id = os.environ.get("COMPARTMENT_ID", "").strip() or self.tenancy
        self.subnet_id = os.environ.get("SUBNET_ID", "").strip()
        self.image_id = os.environ.get("IMAGE_ID", "").strip()
        self.image_name = ""
        self.image_os = os.environ.get("IMAGE_OS", "Canonical Ubuntu").strip()
        self.image_os_version = os.environ.get("IMAGE_OS_VERSION", "24.04").strip()
        self.availability_domains = [
            s.strip()
            for s in os.environ.get("AVAILABILITY_DOMAINS", "").split(",")
            if s.strip()
        ]
        single_ad = os.environ.get("AVAILABILITY_DOMAIN", "").strip()
        if single_ad and single_ad not in self.availability_domains:
            self.availability_domains.insert(0, single_ad)

        self.shape = os.environ.get("SHAPE", "VM.Standard.A1.Flex").strip()
        self.ocpus = env_float("OCPUS", 2)
        self.memory_gb = env_float("MEMORY_GB", 12)
        self.display_name = os.environ.get("DISPLAY_NAME", "arm-free-1").strip()
        self.boot_volume_gb = env_int("BOOT_VOLUME_GB", 100)
        self.boot_volume_vpus_per_gb = env_int("BOOT_VOLUME_VPUS_PER_GB", 120)
        # 抢新机规格轮换（可选）：OCPU:内存GB:引导盘GB，逗号分隔
        self.spec_rotation_raw = os.environ.get("SPEC_ROTATION", "").strip()
        self.spec_rotation = []
        self.assign_public_ip = env_bool("ASSIGN_PUBLIC_IP", True)
        self.ssh_public_key = os.environ.get("SSH_PUBLIC_KEY", "").strip()
        self.ssh_public_key_file = os.environ.get("SSH_PUBLIC_KEY_FILE", "").strip()

        # --- 抢升配参数（仅 MODE=resize 使用） ---
        self.instance_id = os.environ.get("INSTANCE_ID", "").strip()
        self.resize_steps_raw = os.environ.get("RESIZE_STEPS", "").strip()
        self.resize_steps = []
        self.allow_resize_when_stopped = env_bool("ALLOW_RESIZE_WHEN_STOPPED", False)

        # --- 运行行为 ---
        self.dry_run = env_bool("DRY_RUN", False)
        # LIST_IMAGES=1（或命令行 --list-images）：只列出可选镜像，不创建/修改实例
        self.list_images = env_bool("LIST_IMAGES", False)
        if "RESULT_FILE" in os.environ:
            self.result_file = os.environ["RESULT_FILE"].strip()
        else:
            self.result_file = (
                "/app/data/resized.json"
                if self.mode == "resize"
                else "/app/data/snatched.json"
            )
        self.wait_running_timeout = env_int("WAIT_RUNNING_TIMEOUT", 600)
        # 连续多少次「致命类」错误才真正放弃（0 = 遇致命错误立即停止）。
        self.fatal_max_retries = env_int("FATAL_MAX_RETRIES", 5)
        self.log_level = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
        self.egress_ip_url = os.environ.get("EGRESS_IP_URL", "https://ipinfo.io/json").strip()
        self.egress_ip_timeout = env_int("EGRESS_IP_TIMEOUT", 5)
        self.request_timeout = env_int("REQUEST_TIMEOUT", 60)
        self.watchdog_timeout = env_int("WATCHDOG_TIMEOUT", 180)

    def validate(self):
        """启动前校验，缺什么立即退出，避免进了循环才发现配置错。"""
        if self.mode not in ("launch", "resize"):
            raise SystemExit(
                "MODE 必须为 launch 或 resize（当前: '{}'）".format(self.mode)
            )

        required = [
            ("OCI_TENANCY", self.tenancy),
            ("OCI_USER", self.user),
            ("OCI_FINGERPRINT", self.fingerprint),
            ("OCI_KEY_FILE", self.key_file),
            ("OCI_REGION", self.region),
        ]
        if not self.list_images:
            if self.mode == "resize":
                required.append(("INSTANCE_ID", self.instance_id))
            else:
                required.append(("SUBNET_ID", self.subnet_id))

        missing = [name for name, val in required if not val]
        if (
            not self.list_images
            and self.mode == "launch"
            and not self.ssh_public_key
            and not self.ssh_public_key_file
        ):
            missing.append("SSH_PUBLIC_KEY 或 SSH_PUBLIC_KEY_FILE")
        if missing:
            raise SystemExit("缺少必填环境变量: " + ", ".join(missing))
        if not os.path.exists(self.key_file):
            raise SystemExit("OCI 私钥文件不存在: " + self.key_file)

        if not self.list_images:
            if self.mode == "resize":
                if self.resize_steps_raw:
                    try:
                        self.resize_steps = parse_resize_steps(self.resize_steps_raw)
                    except ValueError as e:
                        raise SystemExit(str(e))
                else:
                    if not (math.isfinite(self.ocpus) and math.isfinite(self.memory_gb)):
                        raise SystemExit("OCPUS / MEMORY_GB 数值无效")
                    if self.ocpus <= 0 or self.memory_gb <= 0:
                        raise SystemExit("OCPUS 与 MEMORY_GB 必须大于 0")
                    self.resize_steps = [ResizeSpec(self.ocpus, self.memory_gb)]
            else:
                if not (
                    10 <= self.boot_volume_vpus_per_gb <= 120
                    and self.boot_volume_vpus_per_gb % 10 == 0
                ):
                    raise SystemExit(
                        "BOOT_VOLUME_VPUS_PER_GB 必须为 10、20 或 30~120 之间 10 的倍数（当前: {}）".format(
                            self.boot_volume_vpus_per_gb
                        )
                    )
                if self.spec_rotation_raw:
                    try:
                        self.spec_rotation = parse_spec_rotation(self.spec_rotation_raw)
                    except ValueError as e:
                        raise SystemExit(str(e))
                else:
                    self.spec_rotation = [
                        Spec(self.ocpus, self.memory_gb, self.boot_volume_gb)
                    ]
                # 启动时先把当前规格对齐到第一档，banner / DRY_RUN 展示的就是实际第一档
                self.ocpus, self.memory_gb, self.boot_volume_gb = self.spec_rotation[0]

        if self.retry_min_minutes > self.retry_max_minutes:
            raise SystemExit("RETRY_MIN_MINUTES 不能大于 RETRY_MAX_MINUTES")
        if not 0.0 <= self.extra_rest_probability <= 1.0:
            raise SystemExit("EXTRA_REST_PROBABILITY 必须在 0.0 ~ 1.0 之间")
        if self.fatal_max_retries < 0:
            raise SystemExit("FATAL_MAX_RETRIES 不能为负数")
        if self.request_timeout <= 0:
            raise SystemExit("REQUEST_TIMEOUT 必须大于 0")
        if self.watchdog_timeout < 0:
            raise SystemExit("WATCHDOG_TIMEOUT 不能为负数")
        if self.watchdog_timeout > 0:
            min_wd = max(120, self.request_timeout + 60)
            if self.watchdog_timeout < min_wd:
                self.watchdog_timeout = min_wd

    def oci_config(self):
        cfg = {
            "user": self.user,
            "key_file": self.key_file,
            "fingerprint": self.fingerprint,
            "tenancy": self.tenancy,
            "region": self.region,
        }
        oci.config.validate_config(cfg)
        return cfg

    def ssh_key(self):
        if self.ssh_public_key:
            return self.ssh_public_key
        with open(self.ssh_public_key_file, "r", encoding="utf-8") as f:
            return f.read().strip()


# ---------------------------------------------------------------------------
# 可用域与镜像发现（MODE=launch / LIST_IMAGES 使用）
# ---------------------------------------------------------------------------
def discover_ad_names(cfg, watchdog=None):
    """未指定 AD 时，自动列出当前 region 的所有可用域。"""
    def _fetch():
        identity = oci.identity.IdentityClient(
            cfg.oci_config(),
            timeout=client_timeout(cfg),
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        try:
            ads = identity.list_availability_domains(cfg.compartment_id).data
            return [ad.name for ad in ads]
        finally:
            close_client(identity)

    return retry_readonly("发现可用域", _fetch, watchdog=watchdog)


def _list_images_all(cfg, watchdog=None, **kwargs):
    """分页拉取全部匹配镜像（每页独立重试 + 换新连接 + 喂看门狗），只保留 AVAILABLE 状态。"""
    results = []
    page = None
    while True:
        call_kwargs = dict(kwargs)
        call_kwargs.setdefault("limit", 100)
        if page is not None:
            call_kwargs["page"] = page

        def _fetch_page():
            client = build_compute_client(cfg)
            try:
                return client.list_images(**call_kwargs)
            finally:
                close_client(client)

        resp = retry_readonly("查询镜像列表", _fetch_page, watchdog=watchdog)
        for img in (resp.data or []):
            state = getattr(img, "lifecycle_state", None)
            if state is None or state == "AVAILABLE":
                results.append(img)

        next_page = getattr(resp, "next_page", None)
        has_next = getattr(resp, "has_next_page", bool(next_page))
        if not has_next or not next_page:
            break
        page = next_page
    return results


def _is_minimal_image(img):
    name = (getattr(img, "display_name", None) or "").lower()
    ver = (getattr(img, "operating_system_version", None) or "").lower()
    return "minimal" in name or "minimal" in ver


def _match_version(images, version_text):
    """按词元匹配镜像版本（兼容空格与连字符，如 '24.04 Minimal' 匹配 '...24.04-Minimal...'）。"""
    tokens = version_text.lower().split()
    if not tokens:
        return images
    by_ver = [
        img for img in images
        if all(t in (getattr(img, "operating_system_version", None) or "").lower() for t in tokens)
    ]
    if by_ver:
        return by_ver
    return [
        img for img in images
        if all(
            t in (
                (getattr(img, "display_name", None) or "")
                + " "
                + (getattr(img, "operating_system_version", None) or "")
            ).lower()
            for t in tokens
        )
    ]


def _select_preferred_image(images, cfg):
    """从按 TIMECREATED DESC 排序的候选镜像中挑出最佳镜像：
    除非 IMAGE_OS_VERSION 显式包含 Minimal，否则优先选标准版（非 Minimal）。"""
    if not images:
        return None
    want_minimal = "minimal" in (cfg.image_os_version or "").lower()
    if want_minimal:
        for img in images:
            if _is_minimal_image(img):
                return img
        return images[0]
    for img in images:
        if not _is_minimal_image(img):
            return img
    return images[0]


def _resolve_image_candidates(cfg, watchdog=None):
    """统一解析当前配置匹配的可用镜像列表（供自动发现与 LIST_IMAGES 共用）。"""
    base_kwargs = dict(
        compartment_id=cfg.compartment_id,
        shape=cfg.shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    )

    if cfg.image_os:
        os_kwargs = dict(base_kwargs, operating_system=cfg.image_os)
        if cfg.image_os_version:
            images = _list_images_all(
                cfg,
                watchdog=watchdog,
                operating_system_version=cfg.image_os_version,
                **os_kwargs,
            )
            if images:
                return images
            LOG.info(
                "按精确版本 '%s' 未找到镜像，扩大为在 %s 中按名称/版本匹配 ...",
                cfg.image_os_version, cfg.image_os,
            )
            all_os_images = _list_images_all(cfg, watchdog=watchdog, **os_kwargs)
            return _match_version(all_os_images, cfg.image_os_version)
        return _list_images_all(cfg, watchdog=watchdog, **os_kwargs)

    all_images = _list_images_all(cfg, watchdog=watchdog, **base_kwargs)
    if cfg.image_os_version:
        return _match_version(all_images, cfg.image_os_version)
    return all_images


def validate_image_id(cfg, watchdog=None):
    """手动指定 IMAGE_ID 时，启动阶段校验其存在性与状态，并返回镜像显示名称。"""
    def _fetch():
        client = build_compute_client(cfg)
        try:
            return client.get_image(cfg.image_id).data
        finally:
            close_client(client)

    img = retry_readonly("校验镜像 IMAGE_ID", _fetch, watchdog=watchdog)
    state = getattr(img, "lifecycle_state", None)
    if state and state != "AVAILABLE":
        raise RuntimeError(
            "指定的镜像不可用（lifecycle_state={}）: {} ({})".format(
                state, getattr(img, "display_name", ""), cfg.image_id
            )
        )
    name = getattr(img, "display_name", None) or ""
    if ".a1." in cfg.shape.lower() or "arm" in cfg.shape.lower():
        if name and "aarch64" not in name.lower() and "arm" not in name.lower():
            LOG.warning(
                "镜像名称 '%s' 未包含 aarch64/arm，请确认它兼容当前机型 %s",
                name, cfg.shape,
            )
    LOG.info(
        "镜像校验通过（image）: %s（%s %s）",
        name or cfg.image_id,
        getattr(img, "operating_system", "") or "",
        getattr(img, "operating_system_version", "") or "",
    )
    return name


def discover_image_id(cfg, watchdog=None):
    """IMAGE_ID 留空时，自动选择 IMAGE_OS + IMAGE_OS_VERSION 的最新可用镜像。"""
    if not cfg.image_os:
        raise RuntimeError(
            "IMAGE_ID 与 IMAGE_OS 不能同时留空：请填写 IMAGE_ID，"
            "或设置 IMAGE_OS（例如 Canonical Ubuntu）后再启动"
        )

    images = _resolve_image_candidates(cfg, watchdog=watchdog)
    if not images:
        raise RuntimeError(
            "未找到匹配的可用镜像（shape={} / OS={} / version={}）："
            "请先运行 LIST_IMAGES=1 查看当前区域可选镜像，或手动设置 IMAGE_ID".format(
                cfg.shape, cfg.image_os, cfg.image_os_version or "(全部)"
            )
        )

    chosen = _select_preferred_image(images, cfg)
    LOG.info(
        "自动选择镜像（image）: %s（共 %d 个候选，优先%s最新）",
        chosen.display_name,
        len(images),
        " Minimal " if "minimal" in (cfg.image_os_version or "").lower() else "标准版",
    )
    return chosen.id, chosen.display_name


def list_available_images(cfg, watchdog=None):
    """LIST_IMAGES 模式：列出当前 region 匹配机型的可选镜像，方便手动挑 IMAGE_ID。"""
    scope = cfg.shape
    if cfg.image_os:
        scope += " + {} {}".format(cfg.image_os, cfg.image_os_version or "(全部版本)")
    elif cfg.image_os_version:
        scope += " + 全部系统（过滤 {}）".format(cfg.image_os_version)
    else:
        scope += " + 全部系统"

    images = _resolve_image_candidates(cfg, watchdog=watchdog)
    fallback_all_versions = False
    if not images and cfg.image_os and cfg.image_os_version:
        LOG.info(
            "按版本 '%s' 未匹配到镜像，改为列出 %s 的全部版本供手动挑选",
            cfg.image_os_version, cfg.image_os,
        )
        images = _list_images_all(
            cfg,
            watchdog=watchdog,
            compartment_id=cfg.compartment_id,
            operating_system=cfg.image_os,
            shape=cfg.shape,
            sort_by="TIMECREATED",
            sort_order="DESC",
        )
        fallback_all_versions = True

    if not images:
        LOG.warning("没有找到匹配的可用镜像（%s）。", scope)
        LOG.warning("提示：把 IMAGE_OS 和 IMAGE_OS_VERSION 留空可列出该机型的全部系统镜像。")
        return

    auto_pick_id = None
    if cfg.image_os and not fallback_all_versions:
        auto_pick = _select_preferred_image(images, cfg)
        if auto_pick is not None:
            auto_pick_id = auto_pick.id

    LOG.info("共 %d 个可选镜像（过滤条件：%s）：", len(images), scope)
    for i, img in enumerate(images, 1):
        size_mb = getattr(img, "size_in_mbs", 0) or 0
        size_str = "{:.1f} GB".format(size_mb / 1024.0) if size_mb else "未知"
        created = ""
        if getattr(img, "time_created", None):
            created = img.time_created.strftime("%Y-%m-%d")
        markers = []
        if cfg.image_id and img.id == cfg.image_id:
            markers.append("当前 IMAGE_ID")
        if auto_pick_id and img.id == auto_pick_id and not cfg.image_id:
            markers.append("留空 IMAGE_ID 时自动选这个")
        marker_str = ("  ← " + " / ".join(markers)) if markers else ""
        LOG.info("[%d] %s%s", i, img.display_name, marker_str)
        LOG.info(
            "    系统: %s %s | 大小: %s | 发布: %s",
            img.operating_system, img.operating_system_version, size_str, created,
        )
        LOG.info("    OCID: %s", img.id)

    if fallback_all_versions:
        LOG.info(
            "注意：当前 IMAGE_OS_VERSION='%s' 未直接命中，留空 IMAGE_ID 将无法自动选择；"
            "请从上面挑一个 OCID 填到 .env 的 IMAGE_ID=，或修正 IMAGE_OS_VERSION。",
            cfg.image_os_version,
        )
    elif not cfg.image_os:
        LOG.info(
            "看中哪个就把它的 OCID 填到 .env 的 IMAGE_ID=；"
            "若想自动选镜像，请同时保留 IMAGE_OS 配置。"
        )
    else:
        LOG.info("看中哪个就把它的 OCID 填到 .env 的 IMAGE_ID=；留空则自动选带标记的那一个。")


# ---------------------------------------------------------------------------
# 创建实例（MODE=launch）
# ---------------------------------------------------------------------------
def launch(cfg, compute, ad, token):
    kwargs = {}
    if "flex" in cfg.shape.lower():
        kwargs["shape_config"] = LaunchInstanceShapeConfigDetails(
            ocpus=cfg.ocpus,
            memory_in_gbs=cfg.memory_gb,
        )
    details = LaunchInstanceDetails(
        compartment_id=cfg.compartment_id,
        availability_domain=ad,
        display_name=cfg.display_name,
        shape=cfg.shape,
        source_details=InstanceSourceViaImageDetails(
            source_type="image",
            image_id=cfg.image_id,
            boot_volume_size_in_gbs=cfg.boot_volume_gb,
            boot_volume_vpus_per_gb=cfg.boot_volume_vpus_per_gb,
        ),
        create_vnic_details=CreateVnicDetails(
            subnet_id=cfg.subnet_id,
            assign_public_ip=cfg.assign_public_ip,
        ),
        metadata={"ssh_authorized_keys": cfg.ssh_key()},
        **kwargs,
    )
    return compute.launch_instance(details, opc_retry_token=token)


def attempt_launch(cfg, ad, watchdog=None):
    """单次创建尝试（每次新建干净的 HTTP 连接，避免复用 NAT 半开连接）。
    返回 ("success", response) / ("retry", 说明) / ("fatal", 说明)。"""
    token = str(uuid.uuid4())

    def _call():
        if watchdog:
            watchdog.beat()
        client = build_compute_client(cfg)
        try:
            return launch(cfg, client, ad, token)
        finally:
            close_client(client)

    try:
        resp = _call()
        return "success", resp
    except oci.exceptions.ServiceError as e:
        return classify_error(e)
    except Exception as e:
        LOG.warning("网络异常（%s），换新连接并用同一 token 立即重发一次", e)
        try:
            resp = _call()
            return "success", resp
        except oci.exceptions.ServiceError as e2:
            return classify_error(e2)
        except Exception as e2:
            return RETRY, "重发后仍异常（{}）: {}".format(type(e2).__name__, e2)


def summarize_ssh_key(cfg):
    """只显示密钥类型与注释，不打印密钥本体。"""
    key = cfg.ssh_key().strip()
    if not key:
        return "未设置（缺 SSH_PUBLIC_KEY / SSH_PUBLIC_KEY_FILE）"
    parts = key.split()
    ktype = parts[0] if parts else "?"
    comment = parts[-1] if len(parts) >= 3 else ""
    if comment:
        return "已设置：{} …{}".format(ktype, comment)
    return "已设置：{}".format(ktype)


def print_banner(cfg, egress):
    LOG.info("=" * 60)
    LOG.info("Oracle Cloud 抢机脚本启动（Oracle ARM grabber）")
    LOG.info("区域（region）: %s", cfg.region)
    LOG.info("区间（compartment）: %s", cfg.compartment_id)
    if len(cfg.spec_rotation) > 1:
        LOG.info("机型（shape）: %s", cfg.shape)
        LOG.info(
            "规格轮换（spec rotation，每次尝试依次切换）: %s",
            " → ".join(format_spec(s) for s in cfg.spec_rotation),
        )
        LOG.info("引导盘性能档位（boot volume）: %s VPU/GB", cfg.boot_volume_vpus_per_gb)
    else:
        LOG.info("机型（shape）: %s（%s OCPU / %s GB）", cfg.shape, cfg.ocpus, cfg.memory_gb)
        LOG.info(
            "引导盘（boot volume）: %s GB / %s VPU/GB",
            cfg.boot_volume_gb,
            cfg.boot_volume_vpus_per_gb,
        )
    if cfg.image_name:
        LOG.info("镜像（image）: %s（%s）", cfg.image_name, cfg.image_id)
    else:
        LOG.info("镜像（image）: %s", cfg.image_id)
    LOG.info("子网（subnet）: %s", cfg.subnet_id)
    LOG.info("实例名（display_name）: %s", cfg.display_name)
    LOG.info("分配公网 IPv4（public IPv4）: %s", "是" if cfg.assign_public_ip else "否")
    LOG.info("SSH 密钥（SSH key）: %s", summarize_ssh_key(cfg))
    LOG.info("容器出口 IP（egress IP）: %s", egress)
    LOG.info("基础重试间隔（retry interval）: %.0f ~ %.0f 分钟",
             cfg.retry_min_minutes, cfg.retry_max_minutes)
    LOG.info("额外休息（extra rest）: %.0f%% 概率额外 %.0f ~ %.0f 分钟",
             cfg.extra_rest_probability * 100,
             cfg.extra_rest_min_minutes,
             cfg.extra_rest_max_minutes)
    LOG.info("致命错误容忍（fatal retries）: 连续 %d 次（0=立即停止）",
             cfg.fatal_max_retries)
    LOG.info("单次请求超时（request timeout）: %d 秒 | 看门狗（watchdog）: %s",
             cfg.request_timeout,
             "{} 秒".format(cfg.watchdog_timeout) if cfg.watchdog_timeout else "已禁用")
    LOG.info("=" * 60)


def _run_launch(cfg, watchdog):
    # 解析可用域
    ads = cfg.availability_domains
    if not ads:
        watchdog.beat()
        try:
            ads = discover_ad_names(cfg, watchdog=watchdog)
        except Exception as e:
            LOG.error("无法自动发现可用域，请手动设置 AVAILABILITY_DOMAINS: %s", e)
            return 2
    if not ads:
        LOG.error("没有可用的可用域（AD）")
        return 2
    LOG.info("可用域（availability domains）: %s", ads)

    # 解析或校验镜像
    if not cfg.image_id:
        watchdog.beat()
        try:
            cfg.image_id, cfg.image_name = discover_image_id(cfg, watchdog=watchdog)
        except Exception as e:
            LOG.error("自动发现镜像失败：%s", e)
            return 2
    else:
        watchdog.beat()
        try:
            cfg.image_name = validate_image_id(cfg, watchdog=watchdog)
        except Exception as e:
            LOG.error("镜像 IMAGE_ID 校验失败：%s", e)
            return 2

    watchdog.beat()
    egress = get_egress_info(cfg)
    print_banner(cfg, egress)

    if cfg.dry_run:
        LOG.info("DRY_RUN 模式：配置校验通过，未创建实例，退出")
        return 0

    attempt = 0
    fatal_streak = 0
    try:
        while True:
            watchdog.beat()
            attempt += 1
            idx = attempt - 1
            spec_count = len(cfg.spec_rotation)
            # 规格轮换：每次尝试依次切到下一档（第 1 次对应列表第 1 档）；
            # 多 AD 时每轮规格轮完后 AD 起点顺移 1 位，保证任意 (AD 数, 规格数)
            # 每 len(ads) * len(spec_rotation) 次严格覆盖全部 (AD, 规格) 组合。
            spec = cfg.spec_rotation[idx % spec_count]
            ad = ads[(idx % spec_count + idx // spec_count) % len(ads)]
            cfg.ocpus, cfg.memory_gb, cfg.boot_volume_gb = spec
            if spec_count > 1:
                LOG.info(
                    "第 %d 次尝试（规格 %s，可用域 %s）...",
                    attempt, format_spec(spec), ad,
                )
            else:
                LOG.info("第 %d 次尝试（可用域 %s）...", attempt, ad)

            kind, payload = attempt_launch(cfg, ad, watchdog=watchdog)
            watchdog.beat()
            if kind == "success":
                resp = payload
                fatal_streak = 0
            elif kind == FATAL:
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
            else:
                fatal_streak = 0
                LOG.warning("尝试失败：%s", payload)
                base, extra, total = compute_sleep_seconds(cfg)
                sleep_with_heartbeat(cfg, total, base, extra, watchdog=watchdog)
                continue

            # ---- 抢机成功：立刻关闭看门狗，避免收尾等待 RUNNING 期间被误杀 ----
            watchdog.stop()
            instance_id = resp.data.id
            LOG.info(
                "抢机成功！实例 OCID: %s（规格 %s，可用域 %s）",
                instance_id, format_spec(spec), ad,
            )

            post_client = build_compute_client(cfg)
            try:
                wait_for_running(cfg, post_client, instance_id)
                public_ip = fetch_public_ip(cfg, post_client, instance_id)
            finally:
                close_client(post_client)

            data = {
                "display_name": cfg.display_name,
                "instance_id": instance_id,
                "availability_domain": ad,
                "shape": cfg.shape,
                "ocpus": cfg.ocpus,
                "memory_gb": cfg.memory_gb,
                "image_id": cfg.image_id,
                "image_name": cfg.image_name,
                "boot_volume_gb": cfg.boot_volume_gb,
                "boot_volume_vpus_per_gb": cfg.boot_volume_vpus_per_gb,
                "public_ip": public_ip,
                "region": cfg.region,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
            write_result(cfg, data)

            LOG.info("=" * 60)
            LOG.info("完成：实例已创建")
            LOG.info(
                "中签规格: %s（%s，引导盘 %s VPU/GB，可用域 %s）",
                format_spec(spec), cfg.shape, cfg.boot_volume_vpus_per_gb, ad,
            )
            if public_ip:
                LOG.info("公网 IP: %s", public_ip)
            else:
                LOG.info("公网 IP 暂未拿到，请到控制台或稍后查询")
            LOG.info("实例 OCID: %s", instance_id)
            LOG.info("控制台: https://cloud.oracle.com/compute/instances/%s", instance_id)
            LOG.info("=" * 60)
            return 0

    except KeyboardInterrupt:
        LOG.warning("收到中断信号，退出")
        return 130


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------
def main():
    cfg = Config()
    # 也支持命令行触发：python grabber.py --list-images
    if "--list-images" in sys.argv:
        cfg.list_images = True

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
    )

    try:
        cfg.validate()
    except SystemExit as e:
        print("[致命] " + str(e), file=sys.stderr)
        return 2

    watchdog = Watchdog(cfg.watchdog_timeout)
    watchdog.start()
    try:
        if cfg.list_images:
            if cfg.dry_run:
                LOG.info("LIST_IMAGES 模式优先：本次只列出镜像，忽略 DRY_RUN")
            try:
                list_available_images(cfg, watchdog=watchdog)
            except Exception as e:
                LOG.error("列出镜像失败：%s", e)
                return 2
            return 0

        if cfg.mode == "resize":
            return run_resize(cfg, watchdog)

        return _run_launch(cfg, watchdog)
    finally:
        watchdog.stop()


if __name__ == "__main__":
    sys.exit(main())
