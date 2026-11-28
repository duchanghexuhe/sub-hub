"""模板渲染引擎：分组计算 + mihomo YAML / Shadowrocket conf 双格式渲染。

docs/02 §2~§5 的实现：
- 组清单与语义（🛑 Claude 专用防封号核心、地区组按需生成、AI/流媒体/大厂分组）；
- 所有 url-test/fallback 组统一测速参数（interval 120、tolerance 40、
  max-failed-times 3、timeout 3000、探活 http://cp.cloudflare.com/generate_204）；
- 主版本 rule-providers / RULE-SET 全部指向 NAS（读 AppConfig.base_url）；
- 离线自包含版规则内联（mihomo type: inline + payload；SR 把 .list 展开进 [Rule]）。

公开签名以 docs/INTERFACES.md §3.4 为准；另按模块要求补充：
- build_groups/render_* 增加可选关键字参数 purity（纯净度结果列表，可为空），
  用于 Claude 专用组「评分降序、住宅恒在机房前」的排序；
- build_groups/render_* 增加可选关键字参数 stability（health.stability_index
  的摘要 dict 列表，可为空）：窗口内连续失败判死的节点从 url-test 自动选路组
  剔除（组空回退原成员），Claude 组同评分内存活优先、判死沉底——
  采样数据自动驱动策略，无需人工挑选；
- render_all() 便捷入口：一次产出五份产物文本与统计（组数/节点数/SR 跳过 anytls 数）。

安全纪律：日志只输出计数、组名与节点名，绝不打印订阅 URL 与节点凭据字段。
产物内容确定性强（不含时间戳），同一节点集重复渲染结果一致。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader

from app.config import AppConfig
from app.models import GhSpeedSample, Node, PurityResult

logger = logging.getLogger("subhub.templater")

# ---------------------------------------------------------------- 常量（docs/02 §2/§3/§4）

PROBE_URL = "http://cp.cloudflare.com/generate_204"  # 探活 URL（cloudflare 204）
HEALTH_INTERVAL = 120          # url-test/fallback 统一间隔（秒）
HEALTH_TOLERANCE = 40          # 防延迟抖动来回切换（ms）
HEALTH_MAX_FAILED = 3          # 连续失败即标记不可用
HEALTH_TIMEOUT = 3000          # 快速判死（ms）
RULE_PROVIDER_INTERVAL = 21600  # rule-providers 更新间隔（秒）；6h——拉取失败最迟 6h 自愈，局域网流量代价可忽略

# 固定组名（地区组之外的全部组，顺序即 proxy-groups 中的出现顺序）
G_MAIN = "🚀 节点选择"
G_AUTO = "♻️ 常规自动"
G_CLAUDE = "🛑 Claude 专用"
G_OPENAI = "🎁 OpenAI"
G_GOOGLE_AI = "✨ 谷歌 AI"
G_COPILOT = "🐙 Copilot"
G_AI = "🧠 通用 AI"
G_TG = "📲 Telegram"
G_NETFLIX = "🎬 Netflix"
G_DISNEY = "🏰 Disney+"
G_YOUTUBE = "📺 YouTube"
G_SPOTIFY = "🎵 Spotify"
G_GOOGLE = "📢 谷歌服务"
G_GITHUB = "🐱 GitHub"
G_GITHUB_FAST = "🏆 GitHub 优选"
G_MICROSOFT = "Ⓜ️ 微软服务"
G_APPLE = "🍎 苹果服务"
G_GAME = "🎮 游戏平台"
G_FINAL = "🐟 漏网之鱼"

CLAUDE_MIN_RANK = 3
"""Claude 专用组准入线：纯净度 claude_rank = 3（住宅/家宽/mobile 级出口）才可入组；
干净中小机房 2、大厂云 1、代理标记 0 一票否决，未检测节点无资格——劣质节点不如不用。
全库无合格节点（未扫描/探测不可用）时回退全量候选池：mihomo 拒载空组，组不可为空是硬约束。"""

FIXED_GROUP_ORDER: tuple[str, ...] = (
    G_MAIN, G_AUTO, G_CLAUDE,
    G_OPENAI, G_GOOGLE_AI, G_COPILOT, G_AI, G_TG,
    G_NETFLIX, G_DISNEY, G_YOUTUBE, G_SPOTIFY,
    G_GOOGLE, G_MICROSOFT, G_APPLE, G_GITHUB, G_GAME, G_FINAL,
)

# 未识别地区节点的归属组（docs/02 §1：不会丢失）
OTHER_REGION_GROUP = "🌍 其他"
# 地区组展示名（code → f"{emoji} {中文名}"）；顺序决定组顺序（docs/02 §2 组清单顺序）
REGION_GROUP_META: dict[str, tuple[str, str]] = {
    "HK": ("🇭🇰", "香港"), "TW": ("🇹🇼", "台湾"), "JP": ("🇯🇵", "日本"),
    "SG": ("🇸🇬", "新加坡"), "US": ("🇺🇸", "美国"), "KR": ("🇰🇷", "韩国"),
    "GB": ("🇬🇧", "英国"), "DE": ("🇩🇪", "德国"),
    # 常见扩展地区（cleaner 识别出即自动成组）
    "FR": ("🇫🇷", "法国"), "RU": ("🇷🇺", "俄罗斯"), "IN": ("🇮🇳", "印度"),
    "CA": ("🇨🇦", "加拿大"), "AU": ("🇦🇺", "澳大利亚"), "NL": ("🇳🇱", "荷兰"),
    "TR": ("🇹🇷", "土耳其"), "BR": ("🇧🇷", "巴西"), "AR": ("🇦🇷", "阿根廷"),
    "VN": ("🇻🇳", "越南"), "TH": ("🇹🇭", "泰国"), "PH": ("🇵🇭", "菲律宾"),
    "MY": ("🇲🇾", "马来西亚"), "ID": ("🇮🇩", "印尼"), "IT": ("🇮🇹", "意大利"),
    "ES": ("🇪🇸", "西班牙"), "CH": ("🇨🇭", "瑞士"), "SE": ("🇸🇪", "瑞典"),
    "PL": ("🇵🇱", "波兰"), "UA": ("🇺🇦", "乌克兰"), "AE": ("🇦🇪", "阿联酋"),
    "MX": ("🇲🇽", "墨西哥"), "IL": ("🇮🇱", "以色列"),
}
REGION_CANONICAL_ORDER: tuple[str, ...] = ("HK", "TW", "JP", "SG", "US", "KR", "GB", "DE")

# 组上的 filter 正则（对显式 proxies 成员仅作语义标注；成员清单以 Python 计算为准）。
# 美国正则取 docs/02 §2 模板示意原文。
US_FILTER = r"(?i)美|US|United States|🇺🇸|DMIT|洛杉矶|圣何塞|硅谷"
REGION_FILTERS: dict[str, str] = {
    "HK": r"(?i)港|HK|Hong ?Kong|🇭🇰",
    "TW": r"(?i)台|TW|Taiwan|🇹🇼",
    "JP": r"(?i)日本|JP|Japan|东京|大阪|🇯🇵",
    "SG": r"(?i)新加坡|狮城|SG|Singapore|🇸🇬",
    "US": US_FILTER,
    "KR": r"(?i)韩|KR|Korea|首尔|🇰🇷",
    "GB": r"(?i)英|UK|GB|United Kingdom|伦敦|🇬🇧",
    "DE": r"(?i)德|DE|Germany|法兰克福|🇩🇪",
}

DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parent.parent / "rules_manifest.yaml"
# SR YAML（Clash 兼容导入）产物的 DNS 段。
#
# SR 的 Clash 兼容引擎在没有 dns 段时的缺省行为是「只查 A 记录、丢弃 AAAA」：
# 纯 IPv6 目标域名（家宽无 v4 公网、反代只监听 :::8443 的 NAS 等）在 SR 开着时
# 解析出 v4（过期的 A 记录 / 运营商 NAT 地址）撞死路，关掉 SR 则走 iOS 原生
# happy-eyeballs 解析 AAAA 反而通（2026-10-19 实测：手动加 ipv6/prefer-ipv6 即恢复）。
# SR 设置界面没有 IPv6 开关（2.2.92 实测全树无此项），只能在产物层面下发。
#
# - ipv6: true            允许解析并返回 AAAA
# - prefer-ipv6: true     多地址时优先 v6；双栈目标退回 v4 照常可用
# - enhanced-mode: redir-host  显式关掉 fake-ip：iOS 上纯 v6 域名拿到 fake-ip
#   v4 后仍会走 v4 出口（各家 Clash 兼容实现的缺省值不一，不赌缺省）
SR_YAML_DNS: dict[str, Any] = {
    "enable": True,
    "ipv6": True,
    "prefer-ipv6": True,
    "enhanced-mode": "redir-host",
    "nameserver": [
        "https://doh.pub/dns-query",
        "https://dns.alidns.com/dns-query",
    ],
}
"""国内优先的 DoH：家宽访问 doh.pub/alidns 延迟低且本身走直连规则；
SR 兼容层不消费 fake-ip-filter，纯域名解析不会把内网域名卷进代理。"""

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


# ---------------------------------------------------------------- 数据结构与清单

@dataclass(frozen=True)
class RuleEntry:
    """rules_manifest.yaml 单项的内存形态（docs/INTERFACES.md §3.4）。"""

    name: str
    category: str
    policy: str          # 规则链中该规则集的出口组名或 DIRECT
    behavior: str        # domain / ipcidr / classical
    clash_file: str      # mihomo 缓存文件名（<name>.yaml）
    sr_file: str         # SR 缓存文件名（<name>.list）
    processes: tuple[str, ...] = ()         # 后置进程钉组（RULE-SET 之后、MATCH 之前；仅 Clash 系产物）
    front_processes: tuple[str, ...] = ()   # 前置进程钉组（LAN 护栏之后、RULE-SET 之前；仅 Clash 系产物）


def load_rules_manifest(path: Path | None = None) -> list[RuleEntry]:
    """读取规则清单，按文件顺序返回（顺序即规则链顺序，不得重排）。"""
    manifest_path = Path(path) if path else DEFAULT_MANIFEST_PATH
    doc = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    entries: list[RuleEntry] = []
    for item in doc.get("rules") or []:
        try:
            entries.append(
                RuleEntry(
                    name=str(item["name"]),
                    category=str(item.get("category", "")),
                    policy=str(item["policy"]),
                    behavior=str(item["behavior"]),
                    clash_file=str(item["clash_file"]),
                    sr_file=str(item["sr_file"]),
                    processes=tuple(
                        str(p).strip() for p in (item.get("processes") or []) if str(p).strip()
                    ),
                    front_processes=tuple(
                        str(p).strip() for p in (item.get("front_processes") or []) if str(p).strip()
                    ),
                )
            )
        except KeyError as exc:
            raise ValueError(f"rules_manifest 条目缺少字段 {exc}：{item}") from exc
    return entries


# ---------------------------------------------------------------- 统计与汇总结果

@dataclass
class RenderStats:
    """一次渲染的统计（UI/发布日志用）。"""

    group_count: int                    # 分组数（两格式一致，由 validator 保证）
    node_count: int                     # 参与渲染的真实节点数
    sr_skipped_anytls: int              # SR 因 anytls 开关被跳过的节点数
    region_group_names: list[str] = field(default_factory=list)  # 本次生成的地区组名
    sr_skipped_other: int = 0           # SR 因不支持类型被跳过的节点数


@dataclass
class RenderResult:
    """五份产物文本 + 统计。"""

    clash_yaml: str                     # mihomo 主版本
    sr_conf: str                        # SR 主版本（原生 conf，legacy）
    sr_yaml: str                        # SR 专用 YAML（Clash 兼容格式，推荐）
    clash_offline_yaml: str             # mihomo 离线自包含版
    sr_offline_conf: str                # SR 离线自包含版
    stats: RenderStats


# ---------------------------------------------------------------- 内部小工具

def _real_nodes(nodes: list[Node]) -> list[Node]:
    """防御性过滤：templater 只消费清洗后的真实节点（filtered=True 不渲染）。"""
    real = [n for n in nodes if not n.filtered]
    dropped = len(nodes) - len(real)
    if dropped:
        logger.warning("templater 收到 %d 个被滤节点，已忽略（cleaner 应已剔除）", dropped)
    return real


def _yaml_scalar(value: Any) -> str:
    """YAML 标量的确定序列（JSON 双引号串是合法 YAML 标量，emoji 安全）。"""
    return json.dumps(value, ensure_ascii=False)


def _yaml_block(mapping: dict[str, Any], *, indent: int = 2, dash: bool = False) -> str:
    """把一个 dict 序列化为 YAML 块文本（列表项用 dash=True，首行带 ``- ``）。

    用 PyYAML 保证嵌套结构（ws-opts/alpn 等凭据字段）的合法性，
    jinja2 模板只负责骨架与循环。
    """
    text = yaml.safe_dump(
        mapping, allow_unicode=True, sort_keys=False,
        default_flow_style=False, width=4096,
    )
    lines = text.rstrip("\n").split("\n")
    pad = " " * indent
    if dash:
        return "\n".join([f"{pad}- {lines[0]}"] + [f"{pad}  {ln}" for ln in lines[1:]])
    return "\n".join(f"{pad}{ln}" for ln in lines)


def region_group_name(code: str | None) -> str:
    """地区代码 → 地区组名；未识别代码显示为「🌍 <code>」，None → 🌍 其他。"""
    if code is None:
        return OTHER_REGION_GROUP
    if code in REGION_GROUP_META:
        emoji, zh = REGION_GROUP_META[code]
        return f"{emoji} {zh}"
    return f"🌍 {code}"


def _ordered_present_regions(codes: set[str | None]) -> list[str | None]:
    """按固定顺序排列出现的地区：docs/02 顺序 → 其余字母序 → 🌍 其他 恒最后。"""
    known = [c for c in REGION_CANONICAL_ORDER if c in codes]
    extras = sorted(c for c in codes if c is not None and c not in REGION_CANONICAL_ORDER)
    other: list[str | None] = [None] if None in codes else []
    return known + extras + other


def _region_filter(code: str | None) -> str | None:
    if code is None:
        return None  # 🌍 其他：无地区特征，正则无意义
    if code in REGION_FILTERS:
        return REGION_FILTERS[code]
    return re.escape(code)


def _url_test_group(name: str, members: list[str], *, filter_regex: str | None = None,
                    interval: int = HEALTH_INTERVAL) -> dict[str, Any]:
    group: dict[str, Any] = {"name": name, "type": "url-test"}
    if filter_regex:
        group["filter"] = filter_regex
    group["proxies"] = members
    group["url"] = PROBE_URL
    group["interval"] = interval
    group["tolerance"] = HEALTH_TOLERANCE
    group["max-failed-times"] = HEALTH_MAX_FAILED
    group["timeout"] = HEALTH_TIMEOUT
    return group


def _purity_map(purity: list[PurityResult] | None) -> dict[tuple[str, str], PurityResult]:
    """纯净度结果按 (source_sub, node_name) 索引。

    node_name 为**消歧后最终名**（纯净度检测发生在消歧之后，INTERFACES §5.5：
    节点改名视为新节点重新检测）。查询侧必须用 (node.source_sub, node.name)
    对齐——不能用 Node.key（其名字分量是消歧前原名），否则被重名消歧改名的
    节点永远查不到自己的检测结果。
    """
    return {(p.source_sub, p.node_name): p for p in purity or []}


def _stability_map(stability: list[dict] | None) -> dict[tuple[str, str], dict]:
    """稳定性摘要按 (source_sub, node_name) 索引（health.stability_index 产出）。"""
    return {(s["source_sub"], s["node_name"]): s for s in stability or []}


def _gh_speed_map(gh_speed: list[GhSpeedSample] | None) -> dict[tuple[str, str], GhSpeedSample]:
    """GitHub 吞吐量采样按 (source_sub, node_name) 索引（键语义同 _purity_map）。"""
    return {(g.source_sub, g.node_name): g for g in gh_speed or []}


_BIG_DELAY = 1 << 30


def _stability_sort_key(stat: dict | None) -> tuple:
    """同评分层内的稳定性次序：存活有数据 → 无数据 → 判死沉底。

    有数据存活段内按 成功率降序 → 均延迟升序 → 连续失败升序；
    无数据不等同于死节点，排在该层末尾但不沉到判死之后（实测数据优先，
    缺数据只降位不清退）。
    """
    if stat is None:
        return (1, 0.0, 0, 0)
    avg = stat.get("avg_delay")
    return (
        2 if stat.get("hard_down") else 0,
        -float(stat.get("ok_rate") or 0.0),
        int(avg) if avg is not None else _BIG_DELAY,
        int(stat.get("down_streak") or 0),
    )


def _alive(nodes: list[Node], smap: dict[tuple[str, str], dict]) -> list[Node]:
    """剔除窗口内连续失败判死（hard_down）的节点；健康数据缺失时原样返回。

    只用于 url-test 自动选路组的成员收敛——mihomo 自身会持续测活并避开
    死节点，这里剔除的是「发布时刻已判死」的成员，让初选不踩坑、客户端
    不浪费探测；组清空时由调用方回退原成员清单（mihomo 拒载空组）。
    """
    return [
        n for n in nodes
        if not (smap.get((n.source_sub, n.name)) or {}).get("hard_down")
    ]


def _static_claude_tier(node: Node) -> int:
    """docs/02 §2 静态排序分层：美国家宽 0 → 其他美国 1 → 港/新家宽 2 → 其余 3。"""
    if node.region == "US":
        return 0 if node.residential else 1
    if node.region in ("HK", "SG") and node.residential:
        return 2
    return 3


def order_claude_candidates(nodes: list[Node],
                            purity: list[PurityResult] | None = None,
                            stability: list[dict] | None = None) -> list[Node]:
    """Claude 专用候选池排序（防封号核心，docs/02 §2）。

    - 无检测数据：静态排序「美国家宽 → 其他美国 → 香港/新加坡家宽 → 其余」；
    - 有评分：按 claude_rank 降序，住宅恒在机房之前；未评分节点排在已评分之后，
      其内部仍按静态序（实测数据优先于节点名猜测，docs/04 验收 #7）；
    - 稳定性（health.stability_index，可为空）是同评分层内的次级排序：
      存活优先 → 成功率降序 → 均延迟升序；窗口内连续失败判死的节点沉到该层
      最末——专用组是 select、首位即默认选中，绝不让默认落在挂掉的节点上。
    """
    pmap = _purity_map(purity)
    smap = _stability_map(stability)

    def sort_key(node: Node) -> tuple:
        # 查询键用消歧后最终名（与 _purity_map 的键语义一致，见其 docstring）
        result = pmap.get((node.source_sub, node.name))
        tier = _static_claude_tier(node)
        if result is not None and result.claude_rank is not None:
            residential_after = 0 if result.ip_type == "residential" else 1
            stability_key = _stability_sort_key(smap.get((node.source_sub, node.name)))
            return (0, -int(result.claude_rank), residential_after,
                    *stability_key, tier, node.name)
        return (1, tier, node.name)

    return sorted(nodes, key=sort_key)


def _claude_pool(real: list[Node], purity: list[PurityResult] | None) -> list[Node]:
    """Claude 专用候选池：只收 claude_rank ≥ CLAUDE_MIN_RANK 的已检测节点。

    未检测（无结果/未评分）节点一律不得入组——劣质节点不如不用；全库无合格
    节点（未扫描/探测不可用）时回退全量真实节点池，mihomo 拒载空组是硬约束。
    准入只看纯净度、不看稳定性：若全库合格节点恰好都判死，剔除会让池落空
    触发全量兜底（更糟）；判死节点由排序沉底兜住。
    """
    pmap = _purity_map(purity)
    admitted = [
        n for n in real
        if (r := pmap.get((n.source_sub, n.name))) is not None
        and r.claude_rank is not None and int(r.claude_rank) >= CLAUDE_MIN_RANK
    ]
    return admitted or real


# ---------------------------------------------------------------- 分组计算

def build_groups(nodes: list[Node], *, config: AppConfig,
                 purity: list[PurityResult] | None = None,
                 stability: list[dict] | None = None,
                 gh_speed: list[GhSpeedSample] | None = None,
                 region_presence_nodes: list[Node] | None = None) -> list[dict]:
    """按 docs/02 §2 计算全部 proxy-groups，返回 mihomo 原生 dict 结构。

    - 无节点的地区组不生成（🌍 其他 同理，仅当存在未识别地区节点时生成）；
    - region_presence_nodes：地区组「存在性」的判定节点集。SR 跳过 anytls 时传入
      全量节点，保证两格式组集合一致（某地区在 SR 可见集为空时成员回退 [♻️ 常规自动]）；
    - 美国系 url-test 组（🎁 / 🐙）恒生成，无美国可见节点时成员回退
      [♻️ 常规自动]，避免空 url-test 组导致 mihomo 拒载；
    - ✨ 谷歌 AI（select）覆盖 Gemini / Antigravity 等谷歌 AI 服务：默认首位
      🇺🇸 美国（无美国节点时回退 ♻️ 常规自动），成员含 🛑 Claude 专用、其余地区组
      及全部裸节点，出口异常时可手动切干净节点或日/新/台地区；
    - 🐱 GitHub 恒生成；有 gh_speed 测速数据时追加 🏆 GitHub 优选（fallback，实测
      最快 top-N 存活节点）并按速度重排 🐱 成员（首位=优选组即默认出口），无数据时
      成员为 [♻️ 常规自动, 🚀 节点选择, 各地区组, 全量裸节点]；
    - ♻️ 常规自动只收低倍率：成员为倍率 ≤ max(config.auto_max_rate, 全库最低倍率)
      的节点（省流：常规流量不走高价档；全库无达标倍率时阈值自动放宽到最低档）；
    - purity：纯净度结果（可为空）。有数据时 Claude 专用只收 claude_rank ≥
      CLAUDE_MIN_RANK 的节点，无合格数据时全量池兜底（组不可为空）；
    - stability：稳定性摘要（health.stability_index，可为空）。窗口内连续失败
      判死的节点从 url-test 自动选路组剔除（清空时回退原成员，组不空置），
      Claude 组同评分内存活优先、判死沉底；无数据时行为与不传一致。
    """
    real = _real_nodes(nodes)
    presence = _real_nodes(region_presence_nodes) if region_presence_nodes is not None else real
    smap = _stability_map(stability)

    by_region: dict[str | None, list[Node]] = {}
    for n in real:
        by_region.setdefault(n.region, []).append(n)
    present_codes = _ordered_present_regions({n.region for n in presence})
    region_names = [region_group_name(c) for c in present_codes]

    all_names = [n.name for n in real]
    us_names = [n.name for n in _alive([n for n in real if n.region == "US"], smap)] or [G_AUTO]
    claude_members = [n.name for n in
                      order_claude_candidates(_claude_pool(real, purity), purity, stability)]
    alive_names = [n.name for n in _alive(real, smap)] or list(all_names)

    groups: list[dict] = []
    # 1. 🚀 节点选择：常规自动 → 各地区组 → DIRECT → 全部节点（手动列表保留全量）
    groups.append({
        "name": G_MAIN, "type": "select",
        "proxies": [G_AUTO, *region_names, "DIRECT", *all_names],
    })
    # 2. ♻️ 常规自动：低倍率节点（倍率 ≤ max(阈值, 全库最低倍率)；空池兜底全量）
    if real:
        cutoff = max(config.auto_max_rate, min(n.rate for n in real))
        auto_pool = [n for n in real if n.rate <= cutoff] or real
        auto_pool = _alive(auto_pool, smap) or auto_pool
        auto_names = [n.name for n in auto_pool]
    else:
        auto_names = []
    groups.append(_url_test_group(G_AUTO, auto_names or list(all_names)))
    # 3. 地区组（按需生成；url-test；判死节点剔除，清空回退常规自动）
    for code in present_codes:
        members = [n.name for n in _alive(by_region.get(code, []), smap)] or [G_AUTO]
        groups.append(_url_test_group(region_group_name(code), members,
                                      filter_regex=_region_filter(code)))
    # 4. 🛑 Claude 专用（select 手动锁定；备援 fallback 已删除——它会在主节点
    #    测活抖动时自行换节点，等于给 Claude 引入计划外的 IP 跳变，是封号风险源）
    groups.append({"name": G_CLAUDE, "type": "select", "proxies": list(claude_members)})
    # 5. 🎁 OpenAI / 🐙 Copilot（url-test 美国节点）与 ✨ 谷歌 AI（select 手动可选）
    #    Gemini / Antigravity 对出口地区和 IP 声誉敏感：url-test 在某条美国节点被判
    #    地区不可用时无法手动避开，改为 select（默认首位 🇺🇸 美国，异常时可手切
    #    🛑 Claude 专用 / 🇯🇵 日本 / 🇸🇬 新加坡 / 单个裸节点；无美国节点时首位回退 ♻️ 常规自动）
    groups.append(_url_test_group(G_OPENAI, us_names, filter_regex=US_FILTER))
    us_group = region_group_name("US")
    if us_group in region_names:
        google_ai_members = [us_group, G_CLAUDE, *(r for r in region_names if r != us_group), *all_names]
    else:
        google_ai_members = [G_AUTO, G_CLAUDE, *region_names, *all_names]
    groups.append({"name": G_GOOGLE_AI, "type": "select", "proxies": google_ai_members})
    groups.append(_url_test_group(G_COPILOT, us_names, filter_regex=US_FILTER))
    # 6. 🧠 通用 AI（兜底入口）：美国出口由 🎁 与 🇺🇸 地区组覆盖，
    #    不再单设 ⛳ 美国优质（它与 🇺🇸 美国 成员完全相同的重复组，无规则指向）
    groups.append({
        "name": G_AI, "type": "select",
        "proxies": [G_CLAUDE, G_OPENAI, *region_names],
    })
    # 9. 📲 Telegram（全部节点，追求延迟）
    groups.append(_url_test_group(G_TG, alive_names))
    # 10. 流媒体四个 select（成员=各地区组，保持手动）
    for name in (G_NETFLIX, G_DISNEY, G_YOUTUBE, G_SPOTIFY):
        groups.append({"name": name, "type": "select", "proxies": list(region_names)})
    # 11. 大厂三 select（默认值分别为 ♻️ 常规自动 / DIRECT / DIRECT，首位即默认）
    groups.append({"name": G_GOOGLE, "type": "select",
                   "proxies": [G_AUTO, G_MAIN, *region_names, "DIRECT"]})
    for name in (G_MICROSOFT, G_APPLE):
        groups.append({"name": name, "type": "select",
                       "proxies": ["DIRECT", G_AUTO, G_MAIN, *region_names]})
    # 11.5 🐱 GitHub 专属出口 + 🏆 GitHub 优选：GitHub/ghcr 流量不混入谷歌服务组。
    # Fastly 对机场出口的吞吐量限速与谷歌路径无关、且按出口区分——url-test 按延迟
    # 选路恰好偏爱低延迟的被限速出口（2026-10-07 实测吞吐量差 270 倍）。有测速数据
    # （ghspeed.sweep 定时落库）时：🏆 优选 fallback 组收实测最快 top-N 存活节点
    # （首位存活者即最快，死亡自动顺延次快），🐱 组首位=优选组即默认出口、其余节点
    # 按实测速度降序（未测/失败按原序其后，判死沉底），随配置下发客户机零依赖；
    # 无数据时维持基础形状（默认 ♻️ 常规自动）。不给 DIRECT：GitHub 直连必挂。
    gmap = _gh_speed_map(gh_speed)
    alive_gh = [n for n in real if n.name in set(alive_names)]
    down_gh = [n for n in real if n.name not in set(alive_names)]
    measured = [n for n in alive_gh
                if (gs := gmap.get((n.source_sub, n.name))) is not None
                and gs.speed_mbps is not None]
    measured.sort(key=lambda n: -(gmap[(n.source_sub, n.name)].speed_mbps or 0.0))
    measured_keys = {(n.source_sub, n.name) for n in measured}
    unmeasured = [n for n in alive_gh if (n.source_sub, n.name) not in measured_keys]
    fast_members = [n.name for n in measured[:max(config.ghprobe_top_n, 1)]]
    if fast_members:
        groups.append({
            "name": G_GITHUB_FAST, "type": "fallback",
            "proxies": list(fast_members),
            "url": PROBE_URL, "interval": HEALTH_INTERVAL,
            "tolerance": HEALTH_TOLERANCE, "max-failed-times": HEALTH_MAX_FAILED,
            "timeout": HEALTH_TIMEOUT, "lazy": False,
        })
        groups.append({"name": G_GITHUB, "type": "select",
                       "proxies": [G_GITHUB_FAST, G_AUTO, G_MAIN, *region_names,
                                   *[n.name for n in measured],
                                   *[n.name for n in unmeasured],
                                   *[n.name for n in down_gh]]})
    else:
        groups.append({"name": G_GITHUB, "type": "select",
                       "proxies": [G_AUTO, G_MAIN, *region_names, *all_names]})
    # 12. 🎮 游戏平台（默认 DIRECT）。裸节点全量追加是游戏场景的硬需求：
    # 地区组是 url-test 自动换节点（interval 120s/tolerance 40ms），游戏中途
    # 切换=掉线重连；要钉死单节点必须能直接选中裸节点（2026-10-09 用户实测反馈）
    groups.append({"name": G_GAME, "type": "select",
                   "proxies": ["DIRECT", G_AUTO, G_MAIN, *region_names, *all_names]})
    # 13. 🐟 漏网之鱼（MATCH 落点）：默认 DIRECT——兜底语义「国内优先」（2026-09-29 实测
    # 校准：富途行情裸 IP / 国内长尾落鱼走代理会被判境外发延迟行情；推特视频、TG 视频等
    # 该代理流量由规则链显式归组，鱼组只收真正的长尾。可手动切 🚀 恢复全代理模式）
    groups.append({"name": G_FINAL, "type": "select",
                   "proxies": ["DIRECT", G_MAIN, G_AUTO]})
    return groups


# ---------------------------------------------------------------- 规则链与 rule-providers

LAN_GUARD_RULES: tuple[str, ...] = (
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
    "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
    "IP-CIDR,169.254.0.0/16,DIRECT,no-resolve",   # 链路本地（DHCP 失败自配地址）
    "IP-CIDR,0.0.0.0/8,DIRECT,no-resolve",        # 未指定地址（本机语义）
    "IP-CIDR,100.64.0.0/10,DIRECT,no-resolve",    # CGNAT 运营商级 NAT 段
    "IP-CIDR,224.0.0.0/4,DIRECT,no-resolve",      # IPv4 组播
    "IP-CIDR6,::1/128,DIRECT,no-resolve",         # IPv6 环回
    "IP-CIDR6,fe80::/10,DIRECT,no-resolve",       # IPv6 链路本地
    "IP-CIDR6,fc00::/7,DIRECT,no-resolve",        # IPv6 ULA 局域网（NAS 可能配 ULA）
    "IP-CIDR6,ff00::/8,DIRECT,no-resolve",        # IPv6 组播
)
"""规则链最前端的内建 LAN 直连护栏。

mihomo 拉取 rule-provider 的请求同样经过规则引擎：内核启动时若规则集尚未加载，
该请求会落 MATCH 走代理出去，机场侧无法回源内网 IP（NAS），拉取失败且要等
interval 才重试——全部规则集空转一整天（2026-09-28 claude.com 落漏网之鱼实测）。
内建静态 IP-CIDR/IP-CIDR6 规则不依赖任何 provider，从根上断掉该死锁；
no-resolve 使域名连接跳过匹配，仅裸 IP 命中。SR [Rule] 段同样前置。"""


def _front_process_pin_rules(rules: list[RuleEntry]) -> list[str]:
    """清单 front_processes 字段 → 前置 PROCESS-NAME 规则行（仅 Clash 系产物，SR 端跳过）。

    挂在 LAN_GUARD_RULES 之后、全部 RULE-SET 之前：用于把特定后台进程（如 Antigravity
    的 language_server）的全部非局域网流量直接锁进目标组，避免其访问的隐藏 Google
    子域被后位 Google 规则集抢走落入普通出口；局域网/回环 IPC 仍由 LAN_GUARD_RULES
    优先放行直连。
    """
    return [f"PROCESS-NAME,{p},{e.policy}" for e in rules for p in e.front_processes]


def _process_pin_rules(rules: list[RuleEntry]) -> list[str]:
    """清单 processes 字段 → 后置 PROCESS-NAME 规则行（仅 Clash 系产物，SR 端跳过）。

    进程规则无域名/IP 可匹配，用于把游戏进程的全部流量（联机 API + P2P 裸 IP
    UDP）一锅端归组；iOS 端无进程概念且不认此类型（同 Download 集先例：进程行
    只存在于 Clash 端），必须只进 Clash 链。挂在全部 RULE-SET 之后、MATCH 之前：
    CNCIDR 先把国内 IP 吃掉直连，进程规则只接走境外长尾。
    """
    return [f"PROCESS-NAME,{p},{e.policy}" for e in rules for p in e.processes]


def _clash_rule_lines(rules: list[RuleEntry]) -> list[str]:
    """mihomo rules 列表：LAN 护栏 → 前置进程钉组 → RULE-SET 按清单顺序 → 后置进程钉组 → MATCH。"""
    lines = [
        *LAN_GUARD_RULES,
        *_front_process_pin_rules(rules),
        *(f"RULE-SET,{e.name},{e.policy}" for e in rules),
    ]
    lines.extend(_process_pin_rules(rules))
    lines.append(f"MATCH,{G_FINAL}")
    return lines


def _build_rule_providers(rules: list[RuleEntry], config: AppConfig,
                          *, offline: bool) -> dict[str, dict[str, Any]]:
    """主版本：type http 指向 NAS；离线版：type inline + payload 内联。"""
    providers: dict[str, dict[str, Any]] = {}
    for entry in rules:
        if offline:
            providers[entry.name] = {
                "type": "inline",
                "behavior": entry.behavior,
                "payload": _inline_payload(entry, config),
            }
        else:
            providers[entry.name] = {
                "type": "http",
                "behavior": entry.behavior,
                "url": f"{config.base_url}/rules/{entry.clash_file}",
                "interval": RULE_PROVIDER_INTERVAL,
            }
    return providers


def _read_cached_payload(entry: RuleEntry, config: AppConfig) -> list[str] | None:
    """读 data/rules/ 里 rulesync 缓存的规则内容（yaml payload 优先，.list 兜底）。"""
    yaml_path = config.rules_dir / entry.clash_file
    if yaml_path.exists():
        try:
            doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            payload = doc.get("payload") if isinstance(doc, dict) else None
            if isinstance(payload, list):
                return [str(x).strip() for x in payload if str(x).strip()]
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("规则缓存解析失败，改用其他来源：%s（%s）", entry.name, exc)
    list_path = config.rules_dir / entry.sr_file
    if list_path.exists():
        try:
            lines = []
            for raw in list_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line and not line.startswith("#"):
                    lines.append(line)
            if lines:
                return lines
        except OSError as exc:
            logger.warning("规则缓存读取失败：%s（%s）", entry.name, exc)
    return None


def _manifest_builtin_payload(rule_name: str) -> list[str]:
    """从清单里取自维护条目的 domains/ips，规范成 TYPE,value 行（离线兜底）。

    mihomo classical inline payload 要求显式前缀（DOMAIN-SUFFIX,x），
    裸域名行会坏掉整个 provider，这里不回退裸形态；IP-CIDR/IP-CIDR6 行不带
    no-resolve，SR 端由 _payload_line_to_sr_rule 原样追加策略（IPv6 段必须
    输出 IP-CIDR6，IP-CIDR 不匹配 v6 目标）。增删条目只改 rules_manifest.yaml。
    """
    try:
        doc = yaml.safe_load(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    for item in doc.get("rules") or []:
        if str(item.get("name")) == rule_name:
            domains = item.get("domains") if isinstance(item.get("domains"), list) else []
            ips = item.get("ips") if isinstance(item.get("ips"), list) else []
            lines = [f"DOMAIN-SUFFIX,{str(d).strip()}" for d in domains if str(d).strip()]
            for i in ips:
                cidr = str(i).strip()
                if not cidr:
                    continue
                kind = "IP-CIDR6" if ":" in cidr else "IP-CIDR"
                lines.append(f"{kind},{cidr}")
            return lines
    return []


def _inline_payload(entry: RuleEntry, config: AppConfig) -> list[str]:
    """离线版内联 payload：缓存 yaml → 缓存 .list → 清单内置 domains/ips → 空（告警）。"""
    cached = _read_cached_payload(entry, config)
    if cached is not None:
        return cached
    lines = _manifest_builtin_payload(entry.name)
    if lines:
        return lines
    logger.warning("离线内联缺少规则缓存，payload 为空：%s（请先运行规则镜像）", entry.name)
    return []


def _payload_line_to_sr_rule(line: str, policy: str) -> str:
    """.list 缓存行 / payload 行 → 完整 SR 规则（按行形态补全类型前缀与策略）。

    旧实现对无逗号行一律补 DOMAIN-SUFFIX：domain 集 payload 的 `+.` 列表语法
    （`+.` 是列表后缀语法而非 DOMAIN-SUFFIX 值语法）与 CNCIDR 的裸 IPv6 段
    展开后不匹配任何主机，ChinaMax/Global/CNCIDR 三层在 SR 端整层失效
    （2026-10-09 实测 146,038 条死行 + 3,446 条垃圾行）。分支语义：
    - 含逗号：已是规则片段（DOMAIN-SUFFIX,x / IP-CIDR,x/24,no-resolve），原样补策略；
    - `+.` / 前导 `.`：规则集列表后缀行 → DOMAIN-SUFFIX（去前缀）；
    - 裸 CIDR 含冒号 → IP-CIDR6（SR 语法 IPv6 段必须用 IP-CIDR6）；
    - 裸 IPv4 CIDR → IP-CIDR；
    - 其余裸域 → DOMAIN（精确匹配，与 mihomo domain 行为的裸域语义一致，不放宽为 SUFFIX）。
    """
    if "," in line:            # 已是规则片段（DOMAIN-SUFFIX,x / IP-CIDR,x/24,no-resolve）
        return f"{line},{policy}"
    if line.startswith("+."):
        return f"DOMAIN-SUFFIX,{line[2:]},{policy}"
    if line.startswith("."):   # SR .list 的后缀行写法（.example.com）
        return f"DOMAIN-SUFFIX,{line[1:]},{policy}"
    if re.fullmatch(r"[0-9a-fA-F:]+/\d{1,3}", line):          # 裸 CIDR 含冒号 = IPv6
        return f"IP-CIDR6,{line},{policy}"
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/\d{1,2}", line):  # 裸 IPv4 CIDR
        return f"IP-CIDR,{line},{policy}"
    return f"DOMAIN,{line},{policy}"  # 裸域名（domain 行为的精确匹配语义）


def _sr_rule_lines(rules: list[RuleEntry], config: AppConfig, *, offline: bool) -> list[str]:
    """SR [Rule] 行：主版本 RULE-SET 指 NAS 的 .list；离线版直接展开规则内容。"""
    lines: list[str] = list(LAN_GUARD_RULES)
    for entry in rules:
        if offline:
            payload = _inline_payload(entry, config)
            lines.extend(_payload_line_to_sr_rule(line, entry.policy) for line in payload)
        else:
            lines.append(f"RULE-SET,{config.base_url}/rules/{entry.sr_file},{entry.policy}")
    lines.append(f"FINAL,{G_FINAL}")
    return lines


def _sr_yaml_rule_lines(rules: list[RuleEntry], config: AppConfig) -> list[str]:
    """SR YAML 产物的 rules 列表：与离线版同源展开，仅落尾 FINAL 改为 clash 的 MATCH。"""
    lines = _sr_rule_lines(rules, config, offline=True)
    if lines and lines[-1] == f"FINAL,{G_FINAL}":
        lines[-1] = f"MATCH,{G_FINAL}"
    return lines


def render_sr_yaml(nodes: list[Node], *, config: AppConfig, rules: list[RuleEntry],
                   purity: list[PurityResult] | None = None,
                   stability: list[dict] | None = None,
                   gh_speed: list[GhSpeedSample] | None = None) -> str:
    """渲染 SR 专用 YAML（Clash 兼容格式，规则全内联）。

    SR 原生 conf 无法表达 VLESS REALITY（公钥/短 ID 参数被解析器静默丢弃），
    改走其 Clash 配置导入路径：proxies 的 reality-opts 原样保留；规则内联
    展开（不用 rule-providers），单文件无外链，家中/外网导入同一份即可用。
    节点集与 conf 同口径（anytls 按开关跳过）。
    """
    real = _real_nodes(nodes)
    sr_nodes, skipped_anytls, _ = _prepare_sr_nodes(real, config)
    groups = build_groups(sr_nodes, config=config, purity=purity, stability=stability,
                          gh_speed=gh_speed, region_presence_nodes=real)
    template = _env.get_template("sr.yaml.j2")
    return template.render(
        variant_label="规则全内联",
        node_count=len(sr_nodes),
        group_count=len(groups),
        skipped_anytls=skipped_anytls,
        proxy_blocks=[_yaml_block(p, dash=True) for p in
                      (n.to_clash_proxy() for n in sr_nodes)],
        group_blocks=[_yaml_block(g, dash=True) for g in groups],
        dns_block=_yaml_block(SR_YAML_DNS, dash=False, indent=2),
        rule_lines=[_yaml_scalar(line) for line in _sr_yaml_rule_lines(rules, config)],
    )


# ---------------------------------------------------------------- SR 节点/分组行

def _prepare_sr_nodes(real_nodes: list[Node],
                      config: AppConfig) -> tuple[list[Node], int, int]:
    """按开关剔除 anytls（<6.3 不支持），并剔除无法映射的类型；返回 (可见节点, anytls 跳过数, 其他跳过数)。"""
    sr_nodes: list[Node] = []
    skipped_anytls = 0
    skipped_other = 0
    for node in real_nodes:
        if node.type.lower() == "anytls" and config.skip_anytls:
            skipped_anytls += 1
            continue
        if _sr_proxy_line(node) is None:
            skipped_other += 1
            continue
        sr_nodes.append(node)
    if skipped_anytls:
        logger.info("SR conf 跳过 anytls 节点 %d 个（开关 skip_anytls=%s）",
                    skipped_anytls, config.skip_anytls)
    if skipped_other:
        logger.warning("SR conf 跳过暂不支持类型的节点 %d 个", skipped_other)
    return sr_nodes, skipped_anytls, skipped_other


def _sr_transport_params(cred: dict[str, Any]) -> list[str]:
    """Clash 传输层字段 → SR（Surge 风格）参数。"""
    network = cred.get("network")
    if network == "ws":
        opts = cred.get("ws-opts") or {}
        headers = opts.get("headers") or {}
        host = headers.get("Host") or headers.get("host")
        parts = ["ws=true", f"ws-path={opts.get('path', '/')}"]
        if host:
            parts.append(f"ws-headers=Host:{host}")
        return parts
    if network == "grpc":
        service = (cred.get("grpc-opts") or {}).get("grpc-service-name", "")
        return ["grpc=true", f"grpc-service-name={service}"]
    return []


def _sr_proxy_line(node: Node) -> str | None:
    """[Proxy] 行：vless/ss/trojan/hysteria2 等逐节点直映（Surge 风格键值）。

    无法映射的类型返回 None（调用方计数跳过）。凭据写入产物属预期行为，
    但绝不进日志。
    """
    cred = node.credentials
    ntype = node.type.lower()
    params: list[str] = []
    sni = cred.get("sni") or cred.get("servername") or cred.get("peer")
    if cred.get("skip-cert-verify"):
        params.append("skip-cert-verify=true")
    transport = _sr_transport_params(cred)

    if ntype == "ss":
        cipher = cred.get("cipher") or cred.get("encrypt-method") or "none"
        params += [f"encrypt-method={cipher}", f"password={cred.get('password', '')}"]
    elif ntype == "vmess":
        params += [f"username={cred.get('uuid', '')}",
                   f"encrypt-method={cred.get('cipher', 'auto')}"]
        if cred.get("tls"):
            params.append("tls=true")
        params += transport
    elif ntype == "vless":
        params += [f"username={cred.get('uuid', '')}"]
        if cred.get("tls"):
            params.append("tls=true")
        if cred.get("flow"):
            params.append(f"flow={cred['flow']}")
        params += transport
        # REALITY 公钥/短 ID 是握手必需，缺失则该节点必然超时。SR 配置行存在
        # 两套方言写法，同时输出，不被识别的键会被解析器忽略。
        reality = cred.get("reality-opts") or {}
        pk = reality.get("public-key") or ""
        sid = reality.get("short-id") or ""
        if pk:
            params += [f"reality-public-key={pk}", f"public-key={pk}"]
        if sid:
            params += [f"reality-short-id={sid}", f"short-id={sid}"]
    elif ntype == "trojan":
        params += [f"password={cred.get('password', '')}"]
        params += transport
    elif ntype == "hysteria2":
        params += [f"password={cred.get('password', '')}"]
        if cred.get("obfs"):
            params.append(f"obfs={cred['obfs']}")
        if cred.get("obfs-password"):
            params.append(f"obfs-password={cred['obfs-password']}")
    elif ntype == "anytls":
        params += [f"password={cred.get('password', '')}"]
    elif ntype == "tuic":
        params += [f"uuid={cred.get('uuid', '')}",
                   f"password={cred.get('password', '')}"]
        if cred.get("congestion-controller"):
            params.append(f"congestion-controller={cred['congestion-controller']}")
    else:
        logger.warning("SR 暂不支持节点类型 %r，已跳过：%s", node.type, node.name)
        return None

    if sni and ntype != "ss":
        params.append(f"sni={sni}")
    if cred.get("udp"):
        params.append("udp-relay=true")
    return ", ".join([f"{node.name} = {ntype}", node.server, str(node.port), *params])


def _sr_group_line(group: dict[str, Any]) -> str:
    """[Proxy Group] 行：与 mihomo 同名同语义，参数用 url=…, interval=…, tolerance=… 形式。"""
    parts = [f"{group['name']} = {group['type']}"]
    parts.extend(str(m) for m in group.get("proxies", []))
    for key in ("url", "interval", "tolerance"):
        if key in group:
            parts.append(f"{key}={group[key]}")
    return ", ".join(parts)


# ---------------------------------------------------------------- 渲染入口

def render_clash(nodes: list[Node], *, config: AppConfig, rules: list[RuleEntry],
                 offline: bool = False, purity: list[PurityResult] | None = None,
                 stability: list[dict] | None = None,
                 gh_speed: list[GhSpeedSample] | None = None) -> str:
    """渲染 mihomo（Clash Verge）YAML。offline=True 时规则内联（离线自包含版）。"""
    real = _real_nodes(nodes)
    groups = build_groups(real, config=config, purity=purity, stability=stability,
                          gh_speed=gh_speed)
    proxies = [n.to_clash_proxy() for n in real]
    providers = _build_rule_providers(rules, config, offline=offline)
    template = _env.get_template("clash.yaml.j2")
    return template.render(
        variant_label="离线自包含版" if offline else "主版本",
        offline=offline,
        base_url=config.base_url,
        node_count=len(real),
        group_count=len(groups),
        proxy_blocks=[_yaml_block(p, dash=True) for p in proxies],
        group_blocks=[_yaml_block(g, dash=True) for g in groups],
        provider_blocks=[_yaml_block({name: spec}) for name, spec in providers.items()],
        rule_lines=[_yaml_scalar(line) for line in _clash_rule_lines(rules)],
    )


def render_sr_conf(nodes: list[Node], *, config: AppConfig, rules: list[RuleEntry],
                   offline: bool = False, purity: list[PurityResult] | None = None,
                   stability: list[dict] | None = None,
                   gh_speed: list[GhSpeedSample] | None = None) -> str:
    """渲染 Shadowrocket conf。offline=True 时 .list 内容展开进 [Rule]。

    组与 mihomo 同名同语义：分组结构按全量节点判定（region_presence_nodes），
    成员按 SR 可见节点（anytls 按开关跳过）填充，空地区组回退 ♻️ 常规自动。
    """
    real = _real_nodes(nodes)
    sr_nodes, skipped_anytls, _ = _prepare_sr_nodes(real, config)
    groups = build_groups(sr_nodes, config=config, purity=purity, stability=stability,
                          gh_speed=gh_speed, region_presence_nodes=real)
    proxy_lines = [line for line in (_sr_proxy_line(n) for n in sr_nodes) if line]
    template = _env.get_template("sr.conf.j2")
    return template.render(
        variant_label="离线自包含版" if offline else "主版本",
        offline=offline,
        base_url=config.base_url,
        node_count=len(sr_nodes),
        group_count=len(groups),
        skipped_anytls=skipped_anytls,
        proxy_lines=proxy_lines,
        group_lines=[_sr_group_line(g) for g in groups],
        rule_lines=_sr_rule_lines(rules, config, offline=offline),
    )


def render_all(nodes: list[Node], *, config: AppConfig, rules: list[RuleEntry],
               purity: list[PurityResult] | None = None,
               stability: list[dict] | None = None,
               gh_speed: list[GhSpeedSample] | None = None) -> RenderResult:
    """一次渲染五份产物 + 统计（pipeline 推荐入口）。"""
    real = _real_nodes(nodes)
    sr_nodes, skipped_anytls, skipped_other = _prepare_sr_nodes(real, config)
    groups = build_groups(real, config=config, purity=purity, stability=stability,
                          gh_speed=gh_speed)
    region_names = [region_group_name(c)
                    for c in _ordered_present_regions({n.region for n in real})]
    stats = RenderStats(
        group_count=len(groups),
        node_count=len(real),
        sr_skipped_anytls=skipped_anytls,
        region_group_names=region_names,
        sr_skipped_other=skipped_other,
    )
    logger.info("渲染完成：节点 %d 个，分组 %d 个，SR 跳过 anytls %d 个",
                stats.node_count, stats.group_count, stats.sr_skipped_anytls)
    return RenderResult(
        clash_yaml=render_clash(real, config=config, rules=rules, offline=False,
                                purity=purity, stability=stability, gh_speed=gh_speed),
        sr_conf=render_sr_conf(real, config=config, rules=rules, offline=False,
                               purity=purity, stability=stability, gh_speed=gh_speed),
        sr_yaml=render_sr_yaml(real, config=config, rules=rules,
                               purity=purity, stability=stability, gh_speed=gh_speed),
        clash_offline_yaml=render_clash(real, config=config, rules=rules, offline=True,
                                        purity=purity, stability=stability, gh_speed=gh_speed),
        sr_offline_conf=render_sr_conf(real, config=config, rules=rules, offline=True,
                                       purity=purity, stability=stability, gh_speed=gh_speed),
        stats=stats,
    )
