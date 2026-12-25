# AGY Turbo — Google Antigravity 提速与防坑增强插件

[English README](./README.md)

**零外部依赖（纯 Python 3 标准库）**，同时支持 Antigravity 桌面客户端与 `agy` CLI，一键装上即可解决日常高强度编程的 5 大痛点：

1. **串行调工具慢、MCP 排队堵车 & 改大段代码狂抄旧代码**：常驻并发 MCP（`v1.7.1` 多线程并发分发 + 写锁/编辑锁 + 子进程 `stdin=DEVNULL` / `SIGPIPE` 管道隔离防断连），提供 `batch_search` / `batch_exec` / `batch_edit`，支持**行号锚点替换（兼容多行 `\n` 锚点、保留缩进消歧与行偏移补偿定位）+ `target_not_found` 最近行提示 + 保留文件权限 + `verifyCmd` 改测合一**。
2. **门缝读码重复造轮子 & 同轮并发去重（不挡源码二次核实）**：`<=800` 行中小代码文件一次读全，`>800` 行超大文件单窗收紧至 `500 行 / 24 KB` 并附带 20 分钟已读冷却；同批并行读自动去重无重叠拼接；**跨轮未改文件防重复读精准收窄至 `>=180` 行大篇幅 `.md`/`.txt` 文档**（代码与配置文件跨轮二次核实全面放行，彻底消除切片反扑重读，鼓励模型随时查证最新源码）；>800 行超大文件一次性注入全文件符号目录。
3. **大项目无限容量记忆、防压缩失忆、防幻觉警钟 & 反黑盒播报**：内置**两层无限容量外置记忆**（`MEMORY.md` 仅做轻量纯目录索引，同目录支持**无限个不限字数的独立专题 `.md`** + 未登记专题自动发现，外加跨项目 `_global/`）；支持**开局注入 + 压缩后 `CHECKPOINT` 自动回填（含长寿老窗口缺失目录补发与压缩后防幻觉警钟）+ 主/子代理及跨窗热同步**；内置**高强度自我怀疑与逢想必验规则**；连续 4 轮无字汇报时弹出人话进度摘要，自动跳过所有后台子代理与 `/swarm` 工人免打扰。
4. **语法漏错、改完最后两行不测就报喜 & `/goal` 假完工**：编辑完即刻语法门禁（支持 `.py`/`.json`/`.sh`/`.js`/`.mjs`/`.go`）；`Stop` 钩子以 **0 Token / <35ms** 确定性拦截**「最后一次改代码后未跑任何新鲜验证就交卷」（仅跑 `git status/diff/commit` 或 `rg` 不算验证，纯问答与已测改动 0 额外轮次）**、“清单没完就停摆”和“`/goal` 带脏改动或未勾选 `- [ ]` 结案”，配套**反 5% 毛边保主干可用 + 零信任 `git diff` 独立子代理审查 + 禁报喜假话**规则。
5. **误杀进程、跳过门禁作弊、误提密钥 & 新会话两眼一抹黑**：新会话自动注入增量缓存的全仓模块符号地图、桥接 `CLAUDE.md`；硬拦 `git commit/push/merge --no-verify`（及 `git commit -n` 跳检作弊）、`killall`/`pkill`（含 `bash -c` 包裹）、`~`/`$HOME`/`~/Desktop/*` 根目录 `rm -rf`、`git add` 误暂存 `.env`/私钥、`git clean -fdx`，主干 `git push --force/--force-with-lease` 升级为 `force_ask`，并支持 `.agy-turbo-guard.json` 扩展。

---

## 实测效果对照

- **同题同模型代码重构 + 单测 A/B 实测**：
  - 原生 `edit_file` + `run_command`：`71.7s`、`6` 轮往返、`2,045` 纯代码输出 Token
  - **启用 `agy-turbo` 行号锚点 `batch_edit` + `verifyCmd`**：**`47.7s`（提速 33.5%）**、**`4` 轮（-33%）**、**`1,270` 输出 Token（打字量直降 38%）**
- **超大文件 8 路并行读去重实测**（8,000 行文件）：
  - 去重前：`6,400` 行（大量重复重叠）
  - **去重后**：**`2,400` 行无缝拼接、0 重叠（省 62.5% 上下文 Token）**
- **钩子开销**：单次约 `30–45ms`，**0 额外大模型 Token 消耗**。

---

## 安装方式

### 方式一：通过 `agy` 命令一键安装（推荐）

```bash
agy plugin install https://github.com/Dmatut7/agy-turbo
```

或从本地克隆目录安装：

```bash
agy plugin install /path/to/agy-turbo
```

### 方式二：手动克隆到插件目录

```bash
git clone https://github.com/Dmatut7/agy-turbo.git ~/.gemini/config/plugins/agy-turbo
```

> **提示**：如已安装 `ripgrep`（`brew install ripgrep`），`batch_search` 性能最佳；未安装时会自动降级为 `grep`。若桌面端已打开，安装后刷新 MCP 或重启一次客户端即可加载 `agy-turbo` MCP 工具。

---

## 可选：自定义安全护栏（`.agy-turbo-guard.json`）

无需改源码，在项目根目录放 `.agy-turbo-guard.json` 或在 `~/.gemini/config/agy-turbo-guard.json` 全局配置即可添加你自己的业务保护规则（如屏蔽线上端口、防止误暂存运行态文件）：

```json
{
  "blockedGitAddSuffixes": [
    "config/prod_secrets.json",
    "data/runtime_state.json"
  ],
  "denyPatterns": [
    {
      "pattern": "(?:127\\.0\\.0\\.1|localhost):3306\\b",
      "decision": "deny",
      "reason": "禁止测试命令直连生产 MySQL :3306 端口。"
    }
  ]
}
```

---

## 本地自测与官方规范校验

```bash
python3 -m unittest discover -s tests -v
agy plugin validate . --strict
```

---

## 开源协议

[MIT](./LICENSE)
