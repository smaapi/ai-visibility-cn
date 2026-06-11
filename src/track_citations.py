#!/usr/bin/env python3
"""引用率追踪:双模式测量品牌在 AI 引擎回答中的可见性。

- 输入:queries.yaml 查询矩阵 + engines.json 引擎配置 + brand.config.json 品牌配置(均可由 examples/ 下模板复制,密钥走环境变量;品牌配置缺省时用内置默认)。
- 双模式:支持开关的引擎每条 query 跑 web(联网检索,先行指标)与 model(纯模型记忆,品牌资产指标),分列统计双曲线。
- 检测:品牌词命中(强锚词直接计入;裸缩写须上下文消歧、排除同名实体),大小写不敏感。
- 输出:data/citations.csv 追加行(date,engine,mode,query_id,mentioned,snippet)+ 周度趋势报告。
- 无公开 API 的引擎走人工月检清单(--manual-checklist 生成),报告如实标注覆盖范围,抽样不冒充全量。
"""
import argparse
import csv
import hashlib
import json
import os
import re
import ssl
import sys
import urllib.request
from datetime import date
from pathlib import Path

import yaml

ROOT = Path.cwd()  # 自包含:输出与配置默认相对当前目录
CSV_PATH = ROOT / "data" / "citations.csv"
# 测量分层 schema:三层(提及/来源引用/推荐),失败行计入分母
CSV_FIELDS = ["run_id", "date", "engine", "mode", "query_id", "query_intent", "query_weight",
              "status", "error", "mentioned", "cited_target", "level", "source_urls",
              "snippet", "sentiment", "accuracy", "mislabel", "entity_mismatch", "answer_hash"]
# 旧版字段名:读侧(write_report)兼容,写侧(append_csv)拒绝追加到旧表头文件
LEGACY_CITED_FIELD = "cited_smaapi"

# 推荐层启发式(宽口径,人工抽检兜底)
RECOMMEND_RE = re.compile(r"推荐|建议(使用|选)|首选|优先考虑|recommend|best (option|choice|fit)", re.IGNORECASE)

# 内置默认品牌配置:与历史硬编码行为逐字段等价;pattern 用 (?i:...) 控制大小写敏感性。
# 通过 brand.config.json(--brand-config)整体或逐字段覆盖。
DEFAULT_BRAND_CONFIG = {
    "brand": {
        "name": "ExampleCo",
        "canonical_label": "企业级 AI 网关 / 模型接入平台",
        "our_hosts": ["www.example.com"],
    },
    # 实体解析:强锚词直接计入;裸缩写碰撞多重同名实体,须上下文消歧
    "mention": {
        "strong_patterns": ["(?i:exampleco)", "(?i:example\\s*gateway)"],
        "bare_pattern": "(?<![A-Za-z])EXC(?![A-Za-z])",
        "disambiguators": "(?i:网关|接入|模型路由|(?<![A-Za-z])API(?![A-Za-z])|AI gateway|model access)",
    },
    "collisions": [
        {"pattern": "(?i:挖掘机|excavator)", "label": "EXC 挖掘机(同名实体示例)"},
        {"pattern": "(?i:交易所|exchange)", "label": "EXC 交易所(同名实体示例)"},
    ],
    # 根域上游站混同观察子类
    "root_site_pattern": "AI\\s*API\\s*服务平台",
    # 误称专项:AI 把品牌描述为"中转站"= P0 级纠偏事件;window 为邻接窗口经验值
    "mislabel": {
        "brand_terms": ["EXC", "exampleco"],
        "mislabel_terms": ["中转"],
        "window": 16,
    },
    # {brand} / {canonical_label} 在加载时代入
    "quality_prompt": (
        "你是品牌提及质量分类器。{brand} 的标准称谓是\"{canonical_label}\"。"
        "判断下面这段 AI 回答中对 {brand} 的描述:1) 情绪是 正/中/负 哪一档;2) 描述是否与标准称谓与定位一致(准确/失实)。"
        "只输出 JSON,如 {\"sentiment\":\"中\",\"accuracy\":\"准确\"}。回答片段:\n"
    ),
}


class BrandConfig:
    """品牌检测配置:未提供的字段回落到内置默认。`_` 开头的键视为注释忽略。"""

    def __init__(self, data=None):
        data = data or {}
        d = DEFAULT_BRAND_CONFIG
        brand = {**d["brand"], **data.get("brand", {})}
        mention = {**d["mention"], **data.get("mention", {})}
        mislabel = {**d["mislabel"], **data.get("mislabel", {})}
        self.name = brand["name"]
        self.canonical_label = brand["canonical_label"]
        hosts = brand.get("our_hosts") or ([brand["host"]] if "host" in brand else [])
        if not hosts:
            raise ValueError("brand.our_hosts 至少需要一个主机名")
        self.our_hosts = {h.lower() for h in hosts}
        self.host = next(iter(self.our_hosts))
        self.strong_res = [_compile_pattern(p, f"mention.strong_patterns[{i}]")
                           for i, p in enumerate(mention["strong_patterns"])]
        self.bare_re = _compile_pattern(mention["bare_pattern"], "mention.bare_pattern") if mention["bare_pattern"] else None
        self.disambig_re = _compile_pattern(mention["disambiguators"], "mention.disambiguators") if mention["disambiguators"] else None
        root_pattern = data.get("root_site_pattern", d["root_site_pattern"])
        collisions = list(data.get("collisions", d["collisions"]))
        if root_pattern:
            collisions.append({"pattern": root_pattern, "label": "root_site(根域上游站)"})
        self.collision_res = [(_compile_pattern(c["pattern"], f"collisions[{i}].pattern"), c["label"])
                              for i, c in enumerate(collisions)]
        self.root_site_re = _compile_pattern(root_pattern, "root_site_pattern") if root_pattern else None
        window = int(mislabel["window"])
        brand_alt = "|".join(re.escape(term) for term in mislabel["brand_terms"])
        self.mislabel_res = [
            rx for term in mislabel["mislabel_terms"] for rx in (
                _compile_pattern(rf"({brand_alt})[^。\n]{{0,{window}}}({re.escape(term)})", "mislabel"),
                _compile_pattern(rf"({re.escape(term)})[^。\n]{{0,{window}}}({brand_alt})", "mislabel"),
            )
        ]
        tpl = data.get("quality_prompt", d["quality_prompt"])
        self.quality_prompt = tpl.replace("{brand}", self.name).replace("{canonical_label}", self.canonical_label)


def _compile_pattern(pattern, field):
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{field} 正则无效: {exc}") from exc


BRAND = BrandConfig()  # 模块级默认:中性示例配置;生产使用请提供 brand.config.json


def load_brand_config(path=None):
    """读取品牌配置 JSON;path 为 None 时返回内置默认配置。"""
    if path is None:
        return BrandConfig()
    return BrandConfig(json.loads(Path(path).read_text()))


def detect_mislabel(text, cfg=None):
    cfg = cfg or BRAND
    return any(rx.search(text) for rx in cfg.mislabel_res)


def classify_quality(answer, cfg=None):
    """经可配置的低成本模型自动打标;无密钥时返回空标注(抽样人工复核兜底)。"""
    cfg = cfg or BRAND
    # 开源版:打标引擎经环境变量配置,默认关闭(留空待人工)
    if not (os.environ.get("CLASSIFY_BASE_URL") and os.environ.get("CLASSIFY_MODEL") and os.environ.get(os.environ.get("CLASSIFY_KEY_ENV", ""))):
        return "", ""
    engine = {"model": os.environ["CLASSIFY_MODEL"], "base_url": os.environ["CLASSIFY_BASE_URL"], "api_key_env": os.environ.get("CLASSIFY_KEY_ENV", "")}
    try:
        raw = ask_openai_compatible(engine, cfg.quality_prompt + answer[:1500], {})
        data = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
        return str(data.get("sentiment", "")), str(data.get("accuracy", ""))
    except Exception as exc:
        print(f"  ! 质量打标失败(留空待人工): {exc}", file=sys.stderr)
        return "", ""

try:
    import certifi

    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CTX = ssl.create_default_context()


def _snip(text, m):
    lo, hi = max(0, m.start() - 60), min(len(text), m.end() + 60)
    return text[lo:hi].replace("\n", " ").strip()


def detect_mention(text, cfg=None):
    """返回 (mentioned, snippet, entity_mismatch)。

    规则:强锚品牌词直接计入;裸缩写须满足
    ① 无同名实体标记(碰撞词先判,错配单列)且 ② 上下文含消歧词,方计入提及。
    """
    cfg = cfg or BRAND
    for rx in cfg.strong_res:
        m = rx.search(text)
        if m:
            return True, _snip(text, m), ""
    m = cfg.bare_re.search(text) if cfg.bare_re else None
    if not m:
        return False, "", ""
    for rx, label in cfg.collision_res:
        if rx.search(text):
            return False, _snip(text, m), label
    if cfg.disambig_re and cfg.disambig_re.search(text):
        return True, _snip(text, m), ""
    return False, _snip(text, m), f"未消歧(裸{cfg.name})"


def ask_openai_compatible(engine, query, mode_params):
    payload = {
        "model": engine["model"],
        "messages": [{"role": "user", "content": query}],
        **mode_params,
    }
    req = urllib.request.Request(
        engine["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {os.environ[engine['api_key_env']]}",
        },
    )
    with urllib.request.urlopen(req, timeout=120, context=SSL_CTX) as resp:
        data = json.loads(resp.read().decode())
    citations = data.get("citations") or data.get("search_results") or []
    urls = [c if isinstance(c, str) else (c.get("url") or "") for c in citations]
    return data["choices"][0]["message"]["content"], [u for u in urls if u]


def run_queries(queries, engines, ask_fn=ask_openai_compatible, today=None, classify_fn=classify_quality, run_id=None, cfg=None):
    """对每个 api 引擎 × query × 支持的模式各跑一次,返回结果行列表(schema v3)。

    三层口径:mention(回答提及) ⊂ cited(来源引用含我方 www 主机) / recommended(推荐语境)。
    失败请求落 status=error 行,计入分母——失败不可隐身。
    """
    cfg = cfg or BRAND
    rows = []
    today = today or date.today().isoformat()
    run_id = run_id or f"{today}-{hashlib.sha256(repr(engines).encode()).hexdigest()[:6]}"
    for engine in engines:
        for mode, mode_params in engine["modes"].items():
            for q in queries:
                base = {"run_id": run_id, "date": today, "engine": engine["name"], "mode": mode,
                        "query_id": q["id"], "query_intent": q.get("intent", ""),
                        "query_weight": q.get("weight", ""), "status": "ok", "error": "",
                        "mentioned": 0, "cited_target": 0, "level": "", "source_urls": "",
                        "snippet": "", "sentiment": "", "accuracy": "", "mislabel": 0,
                        "entity_mismatch": "", "answer_hash": ""}
                try:
                    result = ask_fn(engine, q["query"], mode_params)
                except Exception as exc:  # 失败行计入分母
                    print(f"  ! {engine['name']}/{mode}/{q['id']}: {exc}", file=sys.stderr)
                    base.update(status="error", error=str(exc)[:160])
                    rows.append(base)
                    continue
                answer, source_urls = result if isinstance(result, tuple) else (result, [])
                mentioned, snippet, mismatch = detect_mention(answer, cfg)
                cited = any(_host(u) in cfg.our_hosts for u in source_urls)
                recommended = bool(mentioned and RECOMMEND_RE.search(answer))
                level = "recommended" if recommended else ("cited" if cited else ("mention" if mentioned else ""))
                if mentioned and not mismatch and cfg.root_site_re and cfg.root_site_re.search(answer):
                    mismatch = "root_site(混同,保留提及)"
                sentiment, accuracy = _classify_answer(classify_fn, answer, cfg) if mentioned else ("", "")
                base.update(mentioned=int(mentioned), cited_target=int(cited), level=level,
                            source_urls=" ".join(source_urls[:8]), snippet=snippet,
                            sentiment=sentiment, accuracy=accuracy,
                            mislabel=int(mentioned and detect_mislabel(answer, cfg)),
                            entity_mismatch=mismatch,
                            answer_hash=hashlib.sha256(answer.encode()).hexdigest()[:12])
                rows.append(base)
    return rows


def _host(url):
    try:
        return re.match(r"https?://([^/]+)", url).group(1).lower()
    except AttributeError:
        return ""


def _classify_answer(classify_fn, answer, cfg):
    if classify_fn is classify_quality:
        return classify_fn(answer, cfg)
    return classify_fn(answer)


def read_csv_header(csv_path):
    """读取 CSV 首行表头(文件不存在或为空时返回 None)。迁移辅助:用于判断旧表头。"""
    if not Path(csv_path).exists():
        return None
    with open(csv_path, newline="") as fh:
        return next(csv.reader(fh), None)


def append_csv(rows, csv_path=CSV_PATH):
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    header = read_csv_header(csv_path)
    if header and LEGACY_CITED_FIELD in header:
        # fail-loud:按新 fieldnames 追加到旧表头下会造成列义错乱,拒绝写入
        raise SystemExit(
            f"{csv_path} 表头仍含旧字段 {LEGACY_CITED_FIELD},已停止追加。"
            f"请先迁移表头(仅把首行的 {LEGACY_CITED_FIELD} 改名为 cited_target,数据行不动),"
            "或备份旧文件后另起新文件;报告读侧兼容旧表头,历史数据无需改动。")
    new_file = header is None
    with open(csv_path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new_file:
            w.writeheader()
        w.writerows(rows)


def _cited(row):
    """读侧兼容:新字段 cited_target 优先,旧 CSV(表头 cited_smaapi)回落旧字段,旧数据不归零。"""
    return int(row.get("cited_target", row.get(LEGACY_CITED_FIELD, 0)) or 0)


def write_report(csv_path=CSV_PATH, out_dir=None, manual_engines=(), cfg=None):
    cfg = cfg or BRAND
    out_dir = out_dir or ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    year, week, _ = date.today().isocalendar()
    if csv_path.exists():
        with open(csv_path) as f:
            rows = list(csv.DictReader(f))
    else:
        rows = []
    lines = [f"# 引用率周报 {year}-W{week:02d}", ""]
    lines.append("三层口径:提及 ⊃ 来源引用 / 推荐;失败行计入分母。双模式:web=联网检索;model=纯模型记忆。")
    lines.append("")
    is_brand = lambda r: r.get("query_intent", "") == "品牌"
    for seg_name, seg in [("非品牌", lambda r: not is_brand(r)), ("品牌", is_brand)]:
        for mode in ("web", "model"):
            sub_all = [r for r in rows if seg(r) and r["mode"] == mode]
            if not sub_all:
                continue
            lines += [f"## {seg_name} × {mode}", "",
                      "| 日期 | 引擎 | 提及 | 引用 | 推荐 | 失败 | 分母 | 提及率 |", "|---|---|---|---|---|---|---|---|"]
            for key in sorted({(r["date"], r["engine"]) for r in sub_all}):
                s = [r for r in sub_all if (r["date"], r["engine"]) == key]
                m = sum(int(r.get("mentioned", 0) or 0) for r in s)
                c = sum(_cited(r) for r in s)
                rec = sum(r.get("level") == "recommended" for r in s)
                err = sum(r.get("status") == "error" for r in s)
                lines.append(f"| {key[0]} | {key[1]} | {m} | {c} | {rec} | {err} | {len(s)} | {m / len(s):.0%} |")
            lines.append("")
    money = [r for r in rows if not is_brand(r) and r.get("query_weight") == "money"]
    if money:
        mm = sum(int(r.get("mentioned", 0) or 0) for r in money)
        lines.append(f"**主 KPI(非品牌 money 提及率): {mm}/{len(money)} = {mm / len(money):.0%}**")
    if not rows:
        lines.append("暂无数据。")
    # 提及质量子标注 + 中转站误称 P0 单列
    hits = [r for r in rows if r.get("mentioned") == "1"]
    if hits:
        lines += ["", "## 提及质量(子标注)", "",
                  f"- 情绪分布: " + " / ".join(f"{s or '未标'}×{sum(1 for r in hits if r.get('sentiment','') == s)}"
                                              for s in sorted({r.get('sentiment', '') for r in hits})),
                  f"- 准确性: " + " / ".join(f"{a or '未标'}×{sum(1 for r in hits if r.get('accuracy','') == a)}"
                                            for a in sorted({r.get('accuracy', '') for r in hits}))]
    # 实体错配独立统计(不计入提及率)
    mismatches = [r for r in rows if r.get("entity_mismatch")]
    if mismatches:
        lines += ["", f"## 实体错配(裸 {cfg.name} 被解析为他方实体,不计入提及)", ""]
        for label in sorted({r["entity_mismatch"] for r in mismatches}):
            sub = [r for r in mismatches if r["entity_mismatch"] == label]
            lines.append(f"- {label} ×{len(sub)}({', '.join(r['query_id'] for r in sub[:6])})")
    p0 = [r for r in rows if r.get("mislabel") == "1"]
    lines += ["", f"## ⚠️ P0 纠偏事件(AI 误称 {cfg.name} 为中转类)", ""]
    if p0:
        lines += [f"- {r['date']} {r['engine']}/{r['mode']} {r['query_id']}: {r['snippet'][:80]}" for r in p0]
        lines.append("")
        lines.append("处置:触发内容修正循环——定位页强化 + 对应查询内容补强。")
    else:
        lines.append("本期无。")
    lines += ["", f"## 覆盖范围(如实申报)", "", "- 脚本覆盖:以上 API 引擎(官方 API 直连)。",
              f"- 人工月检覆盖(无公开 API):{('、'.join(manual_engines)) or '见 engines.json'}——结果记录在月检清单,不并入本表。"]
    out = out_dir / f"citations-{year}-W{week:02d}.md"
    out.write_text("\n".join(lines) + "\n")
    print(f"报告: {out}")


def write_manual_checklist(queries, manual_engines, out_dir=None):
    out_dir = out_dir or ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    today = date.today()
    lines = [f"# 人工月检清单 {today:%Y-%m}", "",
             "同一查询矩阵,逐引擎人工提问并记录。`提及` 填 是/否;`引用源` 记录回答中给出的链接。", ""]
    for eng in manual_engines:
        lines += [f"## {eng}", "", "| query_id | 查询 | 提及 | 引用源 | 备注 |", "|---|---|---|---|---|"]
        lines += [f"| {q['id']} | {q['query']} |  |  |  |" for q in queries]
        lines.append("")
    out = out_dir / f"manual-checklist-{today:%Y-%m}.md"
    out.write_text("\n".join(lines) + "\n")
    print(f"清单: {out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--engines", default="engines.json")
    ap.add_argument("--queries", default="queries.yaml")
    ap.add_argument("--brand-config", default="brand.config.json",
                    help="品牌配置 JSON(品牌词/域名/碰撞实体/误称规则/打标提示词);默认路径不存在时回落内置默认")
    ap.add_argument("--dry-run", action="store_true", help="只校验配置与计划,不发请求")
    ap.add_argument("--manual-checklist", action="store_true", help="生成人工月检清单后退出")
    args = ap.parse_args()

    if Path(args.brand_config).exists():
        brand = load_brand_config(args.brand_config)
    elif args.brand_config != ap.get_default("brand_config"):
        print(f"品牌配置不存在: {args.brand_config}", file=sys.stderr)
        return 1
    else:
        brand = load_brand_config()

    queries = yaml.safe_load(Path(args.queries).read_text())
    cfg = json.loads(Path(args.engines).read_text())
    engines, manual = cfg["api_engines"], cfg.get("manual_engines", [])

    if args.manual_checklist:
        write_manual_checklist(queries, manual)
        return 0
    skipped = [e["name"] for e in engines if not os.environ.get(e["api_key_env"])]
    engines = [e for e in engines if os.environ.get(e["api_key_env"])]
    if skipped:
        print(f"跳过(缺密钥环境变量): {', '.join(skipped)} —— 覆盖范围按实际申报")
    plan = sum(len(e["modes"]) for e in engines) * len(queries)
    print(f"品牌: {brand.name}(hosts={','.join(sorted(brand.our_hosts))})")
    print(f"计划: {len(engines)} 引擎 × {len(queries)} 查询(含双模式)= {plan} 次调用")
    if args.dry_run:
        for e in engines:
            missing = "" if os.environ.get(e["api_key_env"]) else f"(缺环境变量 {e['api_key_env']})"
            print(f"  - {e['name']}: modes={list(e['modes'])} {missing}")
        return 0
    rows = run_queries(queries, engines, classify_fn=lambda a: classify_quality(a, brand), cfg=brand)
    append_csv(rows)
    write_report(manual_engines=manual, cfg=brand)
    return 0


if __name__ == "__main__":
    sys.exit(main())
