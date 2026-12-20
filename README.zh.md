# Familiar

[English](README.md) | **中文**

一个类似 Claude Code / Codex 的编码代理，**为本地大模型设计**：LM Studio、Ollama、llama.cpp、vLLM，或者任何提供 OpenAI 兼容接口的服务；也可以接云端模型。它能读改代码、跑命令和测试，每个项目 session 都在自己的 git 分支上干活。分层架构参考 [KISS Sorcar](https://github.com/ksenxx/kiss_ai)。

Familiar 围绕本地服务开销最大的环节来设计。任务期间系统提示词和工具定义保持不变，对话只追加、不修改，让服务端持续复用前缀缓存；规则只在对话末尾生效。检查记录（check log）会记下 agent 跑过的测试和其他检查，之后通过文件工具写文件会把已通过的检查标为过期；仍有检查失败时，finish 闸门可以拒绝模型的成功声明；任务结束时，Familiar 会在模型自报的结果旁边存下自己的判定（`verified`、`unverified`、`failing` 或 `n/a`）。

## 论文与当前分支

论文 *Familiar: Measuring the Reliability and Cost of Completion Claims in Local Coding Agents*（链接待补）评测的是 **`eval-freeze-3`** 标签对应的冻结版本。要复现或核查论文里的实测结果，请检出该标签：它的 README 列出了所有实验配置，`SHA256SUMS` 可验证其中的代码与论文运行所用代码一致。

`main` 在该标签之后继续推进，以下改动均未纳入论文评测：

- **修复了论文指出的两处缺陷。** 超长的引号参数不再导致 Bash 调用失败；检查记录按命令实际执行的内容建立索引（`-v 2 > log` 不再丢掉参数 `2`）。
- **按论文建议改进了检查记录。** 实际上没有测到任何东西的运行（不存在的测试标签、缺失的脚本、用法错误）不再记作失败，并会明确告知模型。检查按所测对象匹配，拼写纠正后的运行会顶替之前拼错时的失败记录。模型声明完成时，若有失败的测试运行，程序会把代码恢复到任务改动前的状态再跑一次；如果每一项失败的测试在原始代码上都因同样原因失败，且该原因属于本机环境问题（无网络、缺少模块、警告被当成错误）或测试本身针对其他代码，就不再把这次失败算在本次改动头上：finish 不会被拒绝，最终判定最高为 `unverified`。
- **卡住检测分清了“推进”和“原地打转”。** 检查再次失败时，只要之前失败的项里有了通过的且没有新增失败，或者这次跨过了之前在检查开始前就中断运行的错误，都算有进展；只有一再以同样方式失败才算卡住，中间没改过文件的重跑不计入次数。真正卡住的任务会先带着“改走哪条路、不要再重复什么”的笔记，在新会话里重开一次。
- **之前猜错预期值的页面检查不再拖累任务。** 同一页面在相同文件上后续有另一条检查通过时，先前的失败不再拒绝 finish，最终判定最高为 `unverified`。结束时由程序发起的重跑绝不会顶替其他检查。
- **后续消息约定与 Ask 模式。** 在已有任务的对话里，提问、想法和疑问会先回答而不是直接动手改，报告某处坏了会去修，复现不出来的故障会停下说明而不是没完没了地排查。新增 **Ask** 模式（`fam run --mode ask`，或在状态栏选 Ask），只用只读工具回答、不改任何文件；需要动手修改时切回 Code 即可。
- **联网搜索按顺序兜底，WebFetch 默认拦截本机与私网。** WebSearch 会按你列出的优先级依次尝试各搜索服务（DuckDuckGo、SearXNG、Brave、Tavily、Exa、DeepSeek；新增 Exa），WebFetch 在直抓失败时也可依次回退到 Exa、Tavily 或 DeepSeek；每条结果都会标明由哪个服务返回。DuckDuckGo 将请求判为自动流量而拒绝后，会被跳过 1 分钟（每次翻倍，最长 10 分钟），相同的搜索词则在 30 分钟内直接返回缓存结果。WebFetch 默认拒绝回环、私网、云元数据、多播、非标准数字 IP 与 DNS 重绑定目标（访问内网可在 `web.yaml` 配 `allow_hosts`，且绝不转发给云端抓页或允许公网重定向跳入），修复了 SVG `<title>` 污染页面标题，并在不下载外网图片的前提下保留过滤后的 `<img alt>` 文字。
- **工作区与环境隔离加固。** Bash 直接拒绝系统 `/tmp` 与未指定工作区内目录的 `mktemp`（引导改用 `./tmp/`），自动识别并固定自定义 `venv` 与项目内 `conda` 环境（并在搜索、git 与快照中一并排除），拒绝有局部替代的全局包／配置写操作（`npm -g`、`pip --user/--system`、`git config --global`、`setx` 等）；系统级安装（`winget`、`brew`、`apt`、`pipx`、`conda` 等）走每次单独确认、不缓存的审批（`--yes` 也不自动放行）。
- 其他改进：新的默认建筑线稿工图首页背景（保留动态剪纸庭院作为可选项）、支持含新版控件的 ComfyUI 工作流、更丰富的桌面宠物行为、编辑匹配失败时快得多的“最相似文本”提示、减少状态栏背后的 git 进程数，以及页面隐藏时暂停轮询。

**关于与原始代码的对照测试。** 在单条测试命令运行期间，程序会暂时把文件恢复成改动前的样子（仅在 git 工作树里执行；无法安全重建时会拒绝），跑完后再把 agent 的版本放回。恢复前会先把 agent 的版本复制到临时目录 `familiar-baseline-*`，如果放回失败，这个目录会保留。如果进程在该命令执行期间被强行终止，工作树会停留在原始代码上，agent 的版本保留在那个临时目录里。设置 `FAMILIAR_RULES=all,-original-checks` 可关闭这项对照。

**未包含在本仓库中的内容：** 开发笔记（中文 `docs/` 目录，其中包含部分代码注释里仍会提到的内部计划编号如 `H27`）、写给编码 agent 的说明，以及一项写作实验。

## 环境要求

- Python 3.12 或更新的版本，以及 git。
- Windows 10 或 11（窗口使用 WebView2）、macOS 或 Linux。Windows 上需要安装 Git for Windows：Bash 工具在 Git Bash 里运行。
- 一个模型：LM Studio、llama.cpp 的 `llama-server` 这类 OpenAI 兼容服务，或者某个云端模型的 API key。
- **不需要** Node.js：构建好的界面已经随仓库提供。

## 安装

**Windows：** 运行 `setup.cmd`。它会自动找到 Python 3.12+、创建 `.venv`、安装依赖，并在项目文件夹里生成一个 **Familiar** 快捷方式。

```powershell
setup.cmd                                        # 双击也行
setup.cmd -BaseUrl http://<模型服务>:1234        # 顺便登记你的模型服务
setup.cmd -Dev                                   # 连测试依赖一起装
```

**macOS / Linux：**

```bash
./scripts/setup.sh      # 选项：--base-url http://host:1234、--dev、--headless（无桌面的服务器）
.venv/bin/fam ui
```

**手动安装：**

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev,desktop]"   # Windows：.venv\Scripts\python
```

## 快速上手

下面的 `fam` 在 Windows 上是 `.venv\Scripts\fam`，其他系统是 `.venv/bin/fam`（激活 venv 后直接用 `fam`）。

```bash
# 1. 登记你的模型服务。
fam init --base-url http://<主机>:1234

# 2. 列出模型并测一个：工具调用、prefill 速度、前缀缓存、生成速度、思考开关。
fam models list
fam models test

# 3. 用 app 打开一个项目（加 --browser 就在浏览器里打开，不开窗口）……
fam ui -w path/to/project

# ……或者直接在终端里跑一个任务。
fam run -w path/to/project "测试挂了，找出 bug 并修好，不要改测试。"
```

应用写入的所有内容都存放在检出目录的 `data/` 下（模型注册表、API key、对话数据库、设置）；`data/` 已被 git 忽略。想放到别处可设置 `FAMILIAR_HOME`。

`FAMILIAR_RULES` 用于对照实验时选择启用的规则：不设时全开，逗号分隔的列表为启用名单，`off` 只保留内置规则，`all,-name` 用于关闭某条规则或某项功能。

## 测试

```bash
.venv/bin/python -m pytest            # 离线测试：用脚本化的本地 HTTP 服务代替模型
.venv/bin/python -m pytest -m live    # 端到端测试：连你注册表里的真实模型
```

界面源码在 `frontend/`（React、TypeScript、Vite）；实际运行的是 `src/familiar/server/static` 中构建好的产物。

## 致谢

- **KISS Sorcar**：Koushik Sen 的论文 [KISS Sorcar: A Stupidly-Simple General-Purpose and Software Engineering AI Assistant](https://arxiv.org/abs/2604.23822) 和它的开源实现 [ksenxx/kiss_ai](https://github.com/ksenxx/kiss_ai)。Familiar 的分层架构、写交接笔记续跑、每个 session 一个 worktree 分支，以及记忆设计起点，都来自这里。
- **用量监控（Monitor）**：Familiar 的监控视图（上下文构成、token 用量与速率图表）参考了 [yuhuan-dev/antigravity-usage-monitor](https://github.com/yuhuan-dev/antigravity-usage-monitor/tree/main) 的设计。
- **桌面宠物形象**：五个形象都参考了 B 站 UP 主 [上善无形](https://space.bilibili.com/4456176) 在动态里发布的 AI 形象设定稿。DeepSeek 鲸鱼娘还参考了 [YunYueSama/codex-deepseek-pet](https://github.com/YunYueSama/codex-deepseek-pet) 的 Q 版设定图、[xiaoweigen/deepseek-dafeiyu-assets](https://github.com/xiaoweigen/deepseek-dafeiyu-assets) 的六视图，以及 [ZipZipPipe](https://space.bilibili.com/4168597) 的女仆装设计；完整署名见[它的 NOTICE](assets/pets/deepseek/NOTICE.md)。这些是非官方的同人改编，不代表原作者认可本项目。

## 许可证

[Apache License 2.0](LICENSE)。随界面一起分发的第三方组件（Monaco、Codicons、React 等）列在 [NOTICE](NOTICE) 里，许可原文见 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。例外：`assets/pets/` 里的桌面宠物素材不在 Apache 2.0 覆盖范围内——其中 `assets/pets/deepseek` 改编自社区作品，按 CC BY-NC-SA 4.0（非商业）授权（署名见[它的 NOTICE](assets/pets/deepseek/NOTICE.md)）；其余四只为参考社区角色设定稿的非官方同人改编，仅限非商业个人使用（详见 [assets/pets/README.md](assets/pets/README.md)）。商业使用或再分发请去掉 `assets/pets/`，程序不依赖这些素材即可运行。
