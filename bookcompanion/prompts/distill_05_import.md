# 05_import · 精简导入（程序回填与确定性校验 v2）

精简版与伴读版共用版本存储，走独立接口；导入时程序自动执行原文回填与多维硬校验，模型不手抄原文。

1. POST /api/distill-start：提交 {book_id, version_id, label, model, manifest, source_chunks}。
   - manifest 为 01_map 产出（book 含 strategy 与 source_type，modules 含 source_ids、dropped_ids 与 visual_targets）。
   - source_chunks 为 00_ingest 切片数组 [{id, chapter, text}]。
   - 参考译文不提交：source_chunks 只放原文；Hexagram 等参考译文只在生成阶段作理解脚手架，不进入导入契约。
   - 程序校验：所有切片 ID 必须被某模块 source_ids 覆盖或进入 dropped_ids（附理由）；同名 version 已存在返回 409，永不覆盖。

2. POST /api/distill-module：逐模块提交 {book_id, version_id, module_id, markdown}（markdown 为 02 → 04 → 03 修订后的终稿）。
   - 原文回填：解析 [[src:...]]，从 source_chunks 精准提取对应原句注入折叠原文块（100% 程序回填）。
   - 覆盖与粒度校验：模块声明的 source_ids 必须全部被引用或列入 dropped_ids；单个 ### 小节无锚点，或相邻锚点间纯正文超过 500 字，返回 errors。
   - 结构兑现校验：若 manifest 中该模块 visual_targets 非空，正文必须包含合法 Markdown 表格，否则返回 MISSING_VISUAL_STRUCT。
   - 质量与格式校验：
     - 首行必须以 ## 开头，禁止出现一级标题 #。
     - 拦截伴读标签（[现代修正] 等）及外挂评价句式（「现代学者认为」「作者的局限」等）。
     - 拦截单段超过 250 字的纯正文块、括号二次释义套娃（DOUBLE_GLOSS）、中文引号紧贴 ** 的损坏加粗、标题与正文同行粘连。
   - 字数与口径统计：统计原文字数与精简字数写入 manifest；当 source_type 为 classical 或精简字数高于原文字数时，前端标注「现代精编（高密度古籍转译）」而非「压缩比」。

3. 全部模块 done 后，阅读器按精简模式渲染：无档位徽标与证据标签，原文折叠块按小节就近挂载、支持单开或一键全开，单文件 HTML 导出与伴读一致。

GET /api/distill-spec 返回机器可读的完整契约。
