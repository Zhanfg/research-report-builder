# research-report-builder

研究项目报告构建器 — 由 GitHub Actions(公开仓库,免费无限额度)自动生成研究文档(Markdown / HTML / PDF)产物,并回传网关私聊发送给提交者。

> 仓库为 **public**:公开仓库的 GitHub Actions 免费且无额度限制(原 private 仓库 Actions 额度已用完)。

## 触发方式

由 Telegram 网关 Worker 通过 CircleCI API 触发:

```text
POST https://circleci.com/api/v2/project/gh/<owner>/<repo>/pipeline
Authorization: Bearer <CIRCLECI_API_TOKEN>
Content-Type: application/json

{ "branch": "main", "parameters": { "research_id": 123 } }
```

pipeline 参数 `research_id` 传入 `scripts/fetch_report.py`,从网关 Worker 拉取研究详情与三角色辩论记录,生成 `report.md`,再用 pandoc + weasyprint 产出 HTML 与 PDF。

## 离线渲染(本地 JSON)

无需网络,也无需设置 `RESEARCH_API_BASE`;直接把已保存的报告 JSON 渲染为 `report.md`(默认)、独立 HTML5 文档 `report.html`、纯文本 `report.txt` 或结构化 JSON `report.json`:

```bash
python3 scripts/fetch_report.py --input-json payload.json
cat payload.json | python3 scripts/fetch_report.py --input-json -
python3 scripts/fetch_report.py --input-json payload.json --format html
python3 scripts/fetch_report.py --input-json payload.json --format=txt --stdout
python3 scripts/fetch_report.py --input-json payload.json --format json
```

`--format` 支持 `md`(默认)、`html`、`txt` 与 `json`,也可写作 `--format=md|html|txt|json`;默认输出文件分别为 `report.md`、`report.html`、`report.txt` 与 `report.json`。`txt` 为纯文本渲染,不含 Markdown/HTML 标记,标题、字段、辩论记录上限与截断规则与 Markdown 一致,不安全链接不会输出。`json` 输出单个 `ensure_ascii=False`、2 空格缩进的 JSON 文档,字段为规范化后的结构化值(项目名、提交人、提交时间、状态、安全链接或 null、来源、截断后的目标/讨论内容、讨论数组及总/渲染计数),不含 Markdown/HTML 转义但同样折叠空白、去除控制字符、截断并默认最多渲染 50 条讨论(可用 `--max-discussions` 调整);`--toc` 不适用于 `json`(组合使用会报错)。`--max-discussions N`(也支持 `--max-discussions=N`)调整最多渲染的讨论条数,N 须为 `0..200` 的十进制整数,默认 `50`(与旧行为逐字节一致);`0` 时不渲染任何讨论,但仍保留「另有 X 条记录未渲染」类标注与总/渲染计数语义,`200` 为硬上限;非数字、负数、超范围、空值、缺值或重复指定会报错退出。`--max-body-chars N`(也支持 `--max-body-chars=N`)调整 notes 与每条 discussion content 的单段截断上限,N 须为 `0..100000` 的十进制整数,默认 `20000`(与旧行为逐字节一致);`0` 时非空正文段只保留截断标记 `…（已截断）`,空文本仍为空;对 `md`/`html`/`txt`/`json` 四格式与 `--check` 渲染计数均生效;非数字、负数、超范围、空值、缺值或重复指定会以单行错误+USAGE 报错退出且不写输出文件。`--persona VALUE` 与 `--phase VALUE`(也支持 `--persona=VALUE`/`--phase=VALUE`)按 discussion 的原始 `persona`/`phase` 值精确过滤(大小写敏感,不做标签映射),两者均可重复指定;同一维度多个值之间为 OR,`persona` 与 `phase` 之间为 AND,未知原始值也可作为过滤值;过滤在 `--max-discussions` 截断之前生效,因此四格式与 `--check` 的 `discussions_total`/`discussions_rendered`/「另有 X 条记录未渲染」均按过滤后集合计算,`json` 在启用过滤时额外回显 `persona_filter`/`phase_filter` 数组;空值、缺值会以单行错误+USAGE 报错退出。`--exclude-persona VALUE` 与 `--exclude-phase VALUE`(也支持 `--exclude-persona=VALUE`/`--exclude-phase=VALUE`)按原始 `persona`/`phase` 精确排除(大小写敏感,可重复,同维度多值 OR,未知值合法,非字符串条目不排除),在包含过滤之后、`--max-discussions` 截断之前生效;四格式与 `--check` 的计数/剩余标注按最终过滤后集合计算,`json` 与 `--check` 在启用时额外回显 `exclude_persona_filter`/`exclude_phase_filter`;空值、缺值同样报错退出。`--sort-discussions VALUE`(也支持 `--sort-discussions=VALUE`)按 discussion 原始 `persona`/`phase` 值或原始 `content`/`persona`/`phase` 字符串长度升序稳定排序(`original` 为默认原序且逐字节不变;`content-length` 按原始 `content` 字符串长度升序,`persona-length` 按原始 `persona` 字符串长度升序,`phase-length` 按原始 `phase` 字符串长度升序,均不做空白折叠且不受 `--max-body-chars` 截断影响;同值保持原相对顺序,字段缺失或非字符串条目排在字符串条目之后),在包含/排除过滤之后、`--max-discussions` 截断之前生效;四格式与 `--check` 计数按排序后集合计算,`json` 与 `--check` 在显式指定时额外回显 `sort_discussions`;非法值、空值、缺值或重复指定报错退出。 `--search TEXT`(也支持 `--search=TEXT`)按大小写不敏感子串在 discussion 原始 `persona`/`phase`/`content` 任一字符串字段中搜索,可重复指定且多词为 AND(每词可命中不同字段,非字符串字段不命中),与包含/排除过滤一起在排序与 `--max-discussions` 截断之前生效;四格式与 `--check` 计数按搜索后集合计算,`json` 与 `--check` 在启用时额外回显 `search_filter`;空值、缺值报错退出,未设置时输出逐字节不变。`--exclude-search TEXT`(也支持 `--exclude-search=TEXT`)按大小写不敏感子串在 discussion 原始 `persona`/`phase`/`content` 任一字符串字段中排除,可重复指定且多词为 OR(任一命中即排除,每词可命中不同字段,非字符串字段不命中),在 `--search` 之后、去重/排序与 `--max-discussions` 截断之前生效(同时命中 `--search` 与 `--exclude-search` 时排除优先);四格式与 `--check` 计数按最终集合计算,`json` 与 `--check` 在启用时额外回显 `exclude_search_filter`;空值、缺值报错退出,未设置时输出逐字节不变。`--persona-contains TEXT` 与 `--phase-contains TEXT`(也支持 `--persona-contains=TEXT`/`--phase-contains=TEXT`)按大小写敏感的原始字符串字面子串分别过滤 discussion 的原始 `persona`/`phase`(不做标签映射),均可重复指定;同一维度多个值之间为 OR,`persona-contains` 与 `phase-contains` 之间为 AND,并与所有其他过滤条件以 AND 组合;任一启用时字段缺失或非字符串的条目永不匹配;与 persona/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的计数/剩余标注按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `persona_contains`/`phase_contains` 数组,均未设置时输出逐字节不变;空值、缺值以单行错误+USAGE 报错退出。`--persona-starts-with TEXT` 与 `--phase-starts-with TEXT`(也支持 `--persona-starts-with=TEXT`/`--phase-starts-with=TEXT`)按大小写敏感的原始字符串字面前缀分别过滤 discussion 的原始 `persona`/`phase`(不做标签映射),均可重复指定;同一维度多个值之间为 OR,`persona-starts-with` 与 `phase-starts-with` 之间为 AND,并与所有其他过滤条件以 AND 组合;任一启用时字段缺失或非字符串的条目永不匹配;与 persona/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的计数/剩余标注按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `persona_starts_with`/`phase_starts_with` 数组,均未设置时输出逐字节不变;空值、缺值以单行错误+USAGE 报错退出。`--persona-ends-with TEXT` 与 `--phase-ends-with TEXT`(也支持 `--persona-ends-with=TEXT`/`--phase-ends-with=TEXT`)按大小写敏感的原始字符串字面后缀分别过滤 discussion 的原始 `persona`/`phase`(不做标签映射),均可重复指定;同一维度多个值之间为 OR,`persona-ends-with` 与 `phase-ends-with` 之间为 AND,并与所有其他过滤条件以 AND 组合;任一启用时字段缺失或非字符串的条目永不匹配;与 persona/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的计数/剩余标注按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `persona_ends_with`/`phase_ends_with` 数组,均未设置时输出逐字节不变;空值、缺值以单行错误+USAGE 报错退出。`--exclude-persona-contains TEXT` 与 `--exclude-phase-contains TEXT`(也支持 `--exclude-persona-contains=TEXT`/`--exclude-phase-contains=TEXT`)按大小写敏感的原始字符串字面子串分别排除 discussion 的原始 `persona`/`phase`(不做标签映射),均可重复指定;同一维度多个值之间为 OR(任一命中即排除),两个维度之间同样为 OR(任一维度命中即排除),并与所有其他过滤条件以 AND 形式共同生效;字段缺失或非字符串的条目在该维度永不匹配(因此不会被该维度排除);在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 计数一致;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `exclude_persona_contains`/`exclude_phase_contains` 数组,均未设置时输出逐字节不变;空值、缺值以单行错误+USAGE 报错退出。`--dedupe-discussions` 为无值布尔开关(不接受 `=VALUE`,不可重复指定,否则以单行错误+USAGE 报错退出),在包含/排除/搜索过滤之后、`--sort-discussions` 排序与 `--max-discussions` 截断之前按原始 `(persona, phase, content)` 字符串三元组精确去重(大小写敏感,不做空白折叠或截断,保留首次出现;任一项缺失或非字符串的条目不参与去重、始终保留);四格式与 `--check` 的 `discussions_total`/`discussions_rendered` 及「另有 X 条记录未渲染」均按去重后集合计算,`json` 与 `--check` 仅在启用时额外回显 `dedupe_discussions: true`,未设置时输出逐字节不变。`--reverse-discussions` 为无值布尔开关(不接受 `=VALUE`,不可重复指定),在包含/排除/搜索过滤、去重与 `--sort-discussions` 排序之后、`--max-discussions` 截断之前反转讨论顺序;四格式与 `--check` 计数不变,`json` 与 `--check` 仅在启用时额外回显 `reverse_discussions: true`,未设置时输出逐字节不变。`--discussion-offset N`(也支持 `--discussion-offset=N`)跳过经过包含/排除/搜索过滤、去重、`--sort-discussions` 排序与 `--reverse-discussions` 反转后的前 N 条讨论,在 `--max-discussions` 截断之前生效;N 须为 `0..10000` 的十进制整数,默认 `0`(与旧行为逐字节一致);超出过滤后条数时渲染 0 条讨论,`discussions_total` 仍为过滤后总数,`discussions_rendered` 为 0,「另有 X 条记录未渲染」按未渲染总数(跳过与截断之和,即总数减渲染数)计算;`md`/`html`/`txt`/`json` 与 `--check` 计数一致,`json` 与 `--check` 仅在显式指定时额外回显 `discussion_offset`,非数字、负数、超范围、空值、缺值或重复指定会以单行错误+USAGE 报错退出且不写输出文件。`--min-content-length N` 与 `--max-content-length N`(也支持 `--min-content-length=N`/`--max-content-length=N`)按 discussion 原始 `content` 字符串长度(含两端)过滤,N 须为 `0..100000` 的十进制整数;两者同时指定时须满足 min ≤ max;任一启用时 `content` 缺失或非字符串的条目永不匹配,空字符串长度为 0;长度为原始字符串长度,不做空白折叠且不受 `--max-body-chars` 截断影响(与 `--sort-discussions content-length` 一致);与 persona/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的 `discussions_total`/`discussions_rendered`/「另有 X 条记录未渲染」均按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `min_content_length`/`max_content_length`,均未设置时输出逐字节不变;非数字、负数、超范围、空值、缺值、重复指定或 min > max 均以单行错误+USAGE 报错退出且不写输出文件。`--min-persona-length N` 与 `--max-persona-length N`(也支持 `--min-persona-length=N`/`--max-persona-length=N`)按 discussion 原始 `persona` 字符串长度(含两端)过滤,N 须为 `0..100000` 的十进制整数;两者同时指定时须满足 min ≤ max;任一启用时 `persona` 缺失或非字符串的条目永不匹配,空字符串长度为 0;长度为原始字符串长度,不做空白折叠且不受 `--max-body-chars` 截断影响(与 `--sort-discussions persona-length` 一致);与 persona/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的 `discussions_total`/`discussions_rendered`/「另有 X 条记录未渲染」均按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `min_persona_length`/`max_persona_length`,均未设置时输出逐字节不变;非数字、负数、超范围、空值、缺值、重复指定或 min > max 均以单行错误+USAGE 报错退出且不写输出文件。`--min-phase-length N` 与 `--max-phase-length N`(也支持 `--min-phase-length=N`/`--max-phase-length=N`)按 discussion 原始 `phase` 字符串长度(含两端)过滤,N 须为 `0..100000` 的十进制整数;两者同时指定时须满足 min ≤ max;任一启用时 `phase` 缺失或非字符串的条目永不匹配,空字符串长度为 0;长度为原始字符串长度,不做空白折叠且不受 `--max-body-chars` 截断影响(与 `--sort-discussions phase-length` 一致);与 phase/phase/搜索等过滤一起在 `--dedupe-discussions`、`--sort-discussions`、`--reverse-discussions`、`--discussion-offset` 与 `--max-discussions` 之前生效,四格式与 `--check` 的 `discussions_total`/`discussions_rendered`/「另有 X 条记录未渲染」均按最终过滤后集合计算;`json` 与 `--check` 仅在显式指定对应选项时额外回显 `min_phase_length`/`max_phase_length`,均未设置时输出逐字节不变;非数字、负数、超范围、空值、缺值、重复指定或 min > max 均以单行错误+USAGE 报错退出且不写输出文件。`--toc` 会在报告顶部附近加入目录,列出主要章节与已渲染的辩论记录:Markdown 生成 GitHub 风格 slug 链接,HTML 为标题加上 `id` 属性,txt 为纯文本行(无链接),重复标题自动追加 `-1`/`-2` 后缀;不加 `--toc` 时输出与之前完全一致。`research_id` 仅在网络模式必填,离线模式可省略。`--check` 只校验并在内存中渲染,向 stdout 打印一行 JSON 摘要(`ok`/`lines`/`chars`/`discussions_total`/`discussions_rendered`;显式指定 `--format` 时额外包含 `format`,计数对应所选格式的渲染结果),不写任何文件;与 `--stdout`/`--output` 互斥,适合 CI 预检。`--output PATH` 可改输出路径(父目录须已存在,不自动创建;与 `--stdout` 互斥),默认仍为 `report.md`、`report.html`、`report.txt` 或 `report.json`。离线输入上限为 8 MiB,超限、JSON 非法或结构无效时会以单行错误退出且不会留下不完整的输出文件。

## 部署步骤

1. 新建 GitHub 仓库(如 `limbweave-lab/research-report-builder`),推送本目录内容
2. CircleCI 项目设置中打开该项目,设置环境变量:
   - `RESEARCH_API_BASE`(可选,默认 the gateway URL configured via `RESEARCH_API_BASE`)
3. 在网关 Worker 配置(Cloudflare Secrets)添加:
   - `CIRCLECI_API_TOKEN` — CircleCI 个人 API token 或项目 token
   - `CIRCLECI_RESEARCH_PROJECT` — 如 `limbweave-lab/research-report-builder`
4. 在 CircleCI 项目中配置 outbound webhook 指向网关:
   - URL: `https://collab.axymorrsen.cc/webhook/circleci`
   - 签名 secret 与 Worker 的 `CIRCLECI_WEBHOOK_SECRETS_JSON` 中该项目的值一致
   - 事件: `workflow-completed`、`job-completed`

完成后,资讯中心研究详情页点「生成文档」→ CI 构建 → 产物通过 bot 私聊发送给提交者。

## 产物

- `research-report.md` — 权威文本
- `research-report.html` — 独立 HTML
- `research-report.pdf` — PDF(weasyprint 可用时)
