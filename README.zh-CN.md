# AGY Turbo — Google Antigravity 提速与防坑增强插件

[English README](./README.md)

**零外部依赖（纯 Python 3 标准库）**，同时支持 Antigravity 桌面客户端与 `agy` CLI，一键装上即可解决日常高强度编程的 4 大痛点：

1. **串行调工具慢 & 改大段代码狂抄旧代码**：提供常驻并行 MCP（`batch_search` / `batch_exec` / `batch_edit`），改大块代码支持**行号锚点替换（免重抄旧代码）+ `±15` 行唯一锚点自动贴合（双锚点/单行防漂移报错）+ `verifyCmd` 改测合一**。
2. **门缝读码重复造轮子 & 同轮重复读/反复爆扩**：`<=800` 行中小文件一次读全，`>800` 行超大文件单窗收紧至 `500 行 / 24 KB` 并附带 20 分钟已读冷却（回头复核几十行不再二次爆扩）；同批并行读同一文件自动去重与无重叠拼接；>800 行超大文件一次性注入全文件符号目录。
3. **语法漏错 & 模型半途躺平 / `/goal` 假完工**：编辑完即刻语法门禁；`Stop` 钩子以 **0 Token / <35ms** 确定性拦截“清单没完就彻底停摆”和“`/goal` 带未提交脏改动或未勾选 `- [ ]` 强行结案”，同原因最多硬拦 1 次防跨窗口共享文档连环打断，绝不烧裁判 Token、绝不死循环。
4. **误杀进程 & 新会话两眼一抹黑**：新会话自动注入增量缓存的全仓模块符号地图、桥接 `CLAUDE.md`；拦截 `killall`/`pkill`、根目录 `rm -rf` 和主干 `git push -f`，并支持通过 `.agy-turbo-guard.json` 扩展自定义业务护栏。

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
