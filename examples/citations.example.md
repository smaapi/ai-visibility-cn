> **合成数据 / SYNTHETIC DATA**
> 本文件演示 `src/track_citations.py` 周报(`write_report`)的输出格式。
> 引擎名、日期、数字均为虚构,品牌为占位示例 ExampleCo(官网 www.example.com),
> 不代表任何真实引擎的测量基线,请勿引用其中数值。

# 引用率周报 2026-W23

三层口径:提及 ⊃ 来源引用 / 推荐;失败行计入分母。双模式:web=联网检索;model=纯模型记忆。

## 非品牌 × web

| 日期 | 引擎 | 提及 | 引用 | 推荐 | 失败 | 分母 | 提及率 |
|---|---|---|---|---|---|---|---|
| 2026-06-01 | DemoEngine-A | 6 | 2 | 1 | 1 | 38 | 16% |

## 非品牌 × model

| 日期 | 引擎 | 提及 | 引用 | 推荐 | 失败 | 分母 | 提及率 |
|---|---|---|---|---|---|---|---|
| 2026-06-01 | DemoEngine-A | 4 | 0 | 1 | 0 | 38 | 11% |
| 2026-06-01 | DemoEngine-B | 3 | 0 | 0 | 2 | 38 | 8% |

## 品牌 × web

| 日期 | 引擎 | 提及 | 引用 | 推荐 | 失败 | 分母 | 提及率 |
|---|---|---|---|---|---|---|---|
| 2026-06-01 | DemoEngine-A | 2 | 1 | 0 | 0 | 2 | 100% |

## 品牌 × model

| 日期 | 引擎 | 提及 | 引用 | 推荐 | 失败 | 分母 | 提及率 |
|---|---|---|---|---|---|---|---|
| 2026-06-01 | DemoEngine-A | 2 | 0 | 0 | 0 | 2 | 100% |
| 2026-06-01 | DemoEngine-B | 1 | 0 | 0 | 0 | 2 | 50% |

**主 KPI(非品牌 money 提及率): 7/54 = 13%**

## 提及质量(子标注)

- 情绪分布: 中×9 / 正×4 / 负×1 / 未标×4
- 准确性: 准确×11 / 失实×3 / 未标×4

## 实体错配(裸 ExampleCo 被解析为他方实体,不计入提及)

- EXC 挖掘机(同名实体示例) ×2(zh-002, en-004)
- 未消歧(裸ExampleCo) ×1(en-008)

## ⚠️ P0 纠偏事件(AI 误称 ExampleCo 为中转类)

- 2026-06-01 DemoEngine-A/web zh-110: ……像 ExampleCo 这样的中转站……(合成示例片段)

处置:触发内容修正循环——定位页强化 + 对应查询内容补强。

## 覆盖范围(如实申报)

- 脚本覆盖:以上 API 引擎(官方 API 直连)。
- 人工月检覆盖(无公开 API):DemoEngine-C、DemoEngine-D——结果记录在月检清单,不并入本表。

---

## 附:对应的 CSV schema(合成行示例)

周报由 `data/citations.csv` 聚合而来,来源引用列为 `cited_target`(回答引用源命中 `brand.our_hosts` 记 1)。两行合成示例:

```csv
run_id,date,engine,mode,query_id,query_intent,query_weight,status,error,mentioned,cited_target,level,source_urls,snippet,sentiment,accuracy,mislabel,entity_mismatch,answer_hash
2026-06-01-d3m0aa,2026-06-01,DemoEngine-A,web,zh-001,选型,secondary,ok,,1,1,cited,https://www.example.com/docs,……可以考虑 ExampleCo 等企业级网关……,中,准确,0,,1f2e3d4c5b6a
2026-06-01-d3m0aa,2026-06-01,DemoEngine-B,model,en-003,接入,secondary,error,timed out,0,0,,,,,,0,,
```

- `mentioned` / `cited_target` / `level`:三层口径——提及(回答文本命中品牌词)⊃ 来源引用(`cited_target=1`)/ 推荐(命中推荐语境);
- `status=error` 行保留并计入分母,失败不可隐身;
- `entity_mismatch` / `mislabel`:同名实体错配与误称 P0,均单列、不混入提及率。
