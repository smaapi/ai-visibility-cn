# 发布操作(门 1 建组织后执行)

本仓发布受双门约束(DECISIONS 第 16 条):
- 门 1:GitHub 组织建立 —— **待办(业务侧)**
- 门 2:评审终检 —— ✅ r15 放行(泄漏扫描/README 红线/示例横幅/LICENSE 四项取证通过)

组织建好后,一条命令推送(把 <ORG> 换成组织名):

```bash
cd ~/Documents/sma-geo-oss-monitor
gh repo create <ORG>/ai-visibility-cn --public --source=. --remote=origin --push \
  --description "中文 AI 引擎品牌可见性监测 · 双模式提及率 · 配置化品牌词"
```

推送后回报组织名,主仓 schema.ts 的 sameAs 回填该组织主页(T8 实体闭环),并 redeploy 主站让 JSON-LD 生效。

未推送前:本仓 git init 首提交 8000478,无远端,纯本地。
