# ccswitch-codex

手动将 [CC Switch](https://github.com/farion1231/cc-switch) 当前启用的 Codex 供应商，与 Codex 本地聊天记录（SQLite 状态库 + `sessions/`、`archived_sessions/` 会话元数据）统一同步的工具。

解决在官方账号与第三方中转站之间切换供应商后，Codex 本地历史会话因 `model_provider` 不一致而“消失”或无法正常显示的问题。

## 功能特性

- **一键手动触发**：Windows 下直接双击 `Codex聊天记录手动同步.cmd`，自动安全关闭 Codex、完成同步并重新打开。
- **不常驻后台**：不注册开机自启，不创建计划任务，不修改远程连接与会话归档状态。
- **完整支持压缩会话**：自动兼容新版 Codex 压缩后的 `.jsonl.zst` 会话文件（支持 Python 3.14+ `compression.zstd`、`zstandard` 或系统 `zstd` CLI；无 `zstd` 时自动安全跳过并提示）。
- **版本自适应**：自动识别 `~/.codex/state_*.sqlite` 中最新版本数据库，并动态检测表结构列兼容性。
- **安全防护与原子写入**：
  - 所有文件替换均采用同目录临时文件 + 校验 + 原子 `os.replace`。
  - 默认校验路径边界与符号链接，拒绝修改 `~/.codex` 目录之外的任意路径。
  - 每次写入前先生成滚动 SQLite 备份，并提供 `--restore` 一键安全恢复（自动校验完整性并清理残留 WAL/SHM）。
- **零强制第三方依赖**：纯 Python 3.8+ 标准库即可运行。

## 快速开始

### Windows 图形化使用（推荐）

1. 先在 **CC Switch** 中切换到目标官方账号或第三方中转站。
2. 双击运行 `Codex聊天记录手动同步.cmd`。
3. 等待脚本自动关闭 Codex、完成数据库与会话文件同步，并自动重新启动 Codex。

### 命令行使用（Windows / macOS / Linux）

仅检查不写入（Dry-run）：

```powershell
python .\codex_history_sync.py --dry-run
```

或者直接通过 `.cmd` 入口执行只读检查（不会关闭 Codex）：

```powershell
.\Codex聊天记录手动同步.cmd --dry-run
```

执行实际同步（请先关闭 Codex）：

```powershell
python .\codex_history_sync.py
```

## 常用参数

| 参数 | 说明 |
| --- | --- |
| `--dry-run` | 只检查并输出统计信息，不写入任何文件 |
| `--restore` | 从滚动备份安全恢复 Codex 会话数据库（可搭配 `--dry-run` 先做完整性校验） |
| `--target-provider PROVIDER` | 手动指定目标 `model_provider`（如 `openai`、`custom`），不依赖 CC Switch |
| `--cc-switch-dir DIR` | 指定 CC Switch 数据目录（默认 `~/.cc-switch` 或环境变量 `CODEX_HISTORY_CC_SWITCH_DIR`） |
| `--codex-dir DIR` | 指定 Codex 数据目录（默认 `~/.codex` 或环境变量 `CODEX_HISTORY_CODEX_DIR`） |
| `--state-db FILE` | 显式指定 `state_*.sqlite` 路径（默认自动选择最高版本号，或读取 `CODEX_HISTORY_STATE_DB`） |
| `--no-zst` | 跳过 `.zst` 压缩会话文件，仅处理未压缩的 `.jsonl` |
| `--skip-unindexed` | 仅同步数据库中记录的路径，不额外扫描 `sessions/` 与 `archived_sessions/` |
| `--allow-external-paths` | 允许修改位于 Codex 目录之外的 `rollout_path`（默认出于安全策略跳过） |

`.cmd` 启动脚本额外支持：`--no-restart`（同步后不自动重启 Codex）、`--no-pause`（完成后不等待按键退出）。

## 备份与恢复

每次实际写入前，脚本都会通过 SQLite 在线备份 API 覆盖保存一份滚动备份：

- Windows：`%USERPROFILE%\.codex\history-sync-backup\state_5.sqlite`（随实际数据库文件名一致）
- macOS / Linux：`~/.codex/history-sync-backup/state_5.sqlite`

如需回滚，先关闭 Codex，再执行：

```powershell
python .\codex_history_sync.py --restore
```

> 请勿在存在 `-wal` / `-shm` 伴生文件时直接手动覆盖 `state_5.sqlite`，使用 `--restore` 会自动验证备份完整性并清理过期 WAL/SHM 文件。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
