# docs 三档处理标签（2026-12-12 落地）

frontmatter 字段 `handling_tier: personal|valuable|ordinary`，与主题分类（标题 [cat sub] 前缀）正交。缺失按 ordinary。

- personal（一档个人数据）：健康/财务/身份/凭证/个人记录。不进通用 AI 批处理（ai_console 选篇已跳过）、不喂外部模型、不进数据仓同步；结构分离，单独重视。
- valuable（二档高价值不可再生）：原始记录/置顶要务。只加摘要头不动原文、保留版本、备份优先、禁批量改写。
- ordinary（三档普通资料）：可再生，批量处理灵活。

新文档：save_document 默认 ordinary；标题命中强个人信号自动升 personal 并加 `handling_tier_pending: true` 待确认。编辑保存保留既有档位。

存量筛选顺序：标题先行定普通，标题含线索才读 AI 摘要头定档，不读全文。
