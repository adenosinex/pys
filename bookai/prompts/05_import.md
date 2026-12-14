# AI 导入规格（agent 独立导入用）

目标：把一本书的伴读作为一个新版本导入 AI 伴读。导入永远新建版本，不覆盖已有版本。

## 流程
1. GET /import 与 /api/import-spec，读全部 prompt（01–05）。
2. 探针：按 01_probe 生成 manifest 草案，probe_verified=false；人工确认目录与 source_mode 后才批量生成。
3. 先 POST /api/import-start 提交 manifest（全部模块 pending）创建新版本骨架：book_id、version_id（新名）、label、model（本版所用模型，必须如实）、manifest。
4. 分块自由：可按 manifest 预定模块导入，也可自由分块——import-module 带 module{title,part,file} 即可新建一个分块模块。最好按阅读顺序逐块生成并立即 POST /api/import-module 增量导入（book_id、version_id、module_id、markdown），不要等全部完成再一起导入，这样已导入部分立刻可读；顺序只是推荐，乱序也会被接受。
5. 兼容性由导入程序逐模块自动验证（结构、Markdown 契约、标签闭合、防覆盖）并返回进度；agent 不需要逐次人工打开检验，程序报告失败时按错误修正该模块后重提。
6. POST /api/import 一次性整包提交只用于导入已有的完整文本，不用于逐模块生成流程。

## manifest 要求
- book: id/title/author/pub_year/source_mode/probe_verified/version_label/model/version_note 必填。
- original_toc: 原书章节 id+label。
- modules: id/title/part(guide|companion|extension)/level(L0|L1|L2)/file/anchors/status/source_state。
- companion 模块按原书结构弱连接组织，不做逐句对应；extension 模块必须先证明原书缺口。

## Markdown 契约
- 模块文件禁止一级标题（# ），小节从 ## 开始。
- companion 每小节以 `> **原书靶点**：` 开头锁定原书观点，再写增量。
- extension 以 `> **缺口证明**：` 开头。
- 证据标签闭合集合（反引号）：`[基础史实]`、`[学界共识]`、`[现代修正]`、`[学术争议]`、`[跨学科框架]`、`[记忆待核]`。集合外标签会被导入校验拒绝。
- Delta-Only：不复述原书，只给纠错、更好解释、现代研究增量。
- 无原文（no_text）时：不编页码、不假装引用原句、不臆造细节；转述标明为大意。
- 数字：估算必须在正文标明“估算/推算”及口径，不把估算写成史实。
- 价值判断与史实分开评估；争议问题列入争议部分，不强行裁断。
- 每节建议结构：说法定位 → 错误或过时之处（说法→证据→结论）→ 难懂之处的现代解释 → 争议未定。

## 版本规则
- version_id 必须新；同名返回 409，禁止覆盖或删除旧版。
- model 字段如实写生成模型；导入外部文本时写“用户提供文本（原始生成模型未注明）”一类，不得猜测。
- 旧版在阅读器抽屉可切换，每个版本开头显示其模型。

靶点行格式：> **原书靶点** `[档位｜形态]`：...（档位 -2..+2 或立场）。版本派生：import-start 可带 base_version_id，新版自动克隆旧版已导入模块，只需覆写变更模块。审校：生成后用独立模型按 06_audit 审校，结果 POST /api/import-audit 挂到版本。校验分 errors（阻断）与 warnings（放行提示），warnings 不必重生成整块。guide 模块不强制靶点/缺口证明头。
