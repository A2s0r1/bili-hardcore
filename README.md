# bili-hardcore

B 站硬核会员答题助手：一个包含本地 CLI 的 Agent Skill。

仓库：<https://github.com/A2s0r1/bili-hardcore>

它把登录二维码、图片验证码、逐题读取、答案提交和本地错题记录做成命令行工具；题目答案由当前会话模型直接判断，不需要额外配置模型 API。

## 现在推荐的使用方式：Skill

技能文件在：

```text
.agents/skills/bili-hardcore/SKILL.md
```

克隆仓库后建立软链接即可：

```bash
git clone https://github.com/A2s0r1/bili-hardcore.git
cd bili-hardcore
mkdir -p ~/.agents/skills ~/.dsh/skills
ln -s "$(pwd)/.agents/skills/bili-hardcore" ~/.agents/skills/bili-hardcore
ln -s "$(pwd)/.agents/skills/bili-hardcore" ~/.dsh/skills/bili-hardcore
```

也可以直接复制整个 `.agents/skills/bili-hardcore` 目录到对应位置。

### Skill 的调用流程

```bash
python3 "$SKILL_DIR/scripts/run.py" status
python3 "$SKILL_DIR/scripts/run.py" login-start
python3 "$SKILL_DIR/scripts/run.py" login-poll --wait 20
python3 "$SKILL_DIR/scripts/run.py" begin --categories "知识,文史"
python3 "$SKILL_DIR/scripts/run.py" captcha-submit --code "<验证码>"
python3 "$SKILL_DIR/scripts/run.py" next
python3 "$SKILL_DIR/scripts/run.py" answer --choice C
python3 "$SKILL_DIR/scripts/run.py" result
```

对应流程：

1. `status` 查看登录态和当前 `stage`
2. 未登录时 `login-start` 生成二维码，展示给用户扫码；用户确认后 `login-poll`
3. `stage=0/1` 时 `begin` 取分区和验证码；`captcha-submit` 通过后返回第一题
4. 每次 `answer` 成功后，下一题直接包含在返回值里，不需要再调用 `next`
5. 返回 `status="finished"` 或 `question_num=100` 时结束

`next` 只用于恢复进度、开始一轮答题或 `answer` 返回 `status="answered"` 时重新取题。

### 计分与提前结束

- 每次 `answer` 后会调用 `answer/result`，返回值里的 `previous_answer` 包含该题是否正确和当前分数。
- 当前接口没有独立的“提前交卷”方法；`answer/exit` 是退出并丢弃当前进度，所以达到 60 分后仍继续完成剩余题目。

### 验证码

- `begin` 返回 `captcha_image` 后会优先让当前模型读图识别。
- 识别不了时，把图片给用户看，由用户输入验证码。
- 提交失败返回 `captcha_failed` 时通常会带新的验证码图片。

### 登录二维码

- `login-start` 返回 `qr_png` 以及深色/浅色背景的终端二维码文本。
- 界面支持图片时优先展示 `qr_png`。
- 纯文本界面使用 `qr_ascii_dark_bg` 或 `qr_ascii_light_bg`。

## Skill 目录

```text
.agents/skills/bili-hardcore/
├── SKILL.md
├── requirements.txt
└── scripts/
    ├── bili_cli.py
    └── run.py
```

`run.py` 会自动寻找仓库中的 `.venv/bin/python`，找不到时使用当前 `python3`。依赖只有：

```bash
python3 -m pip install -r .agents/skills/bili-hardcore/requirements.txt
```

## 打包

本地构建旧版单文件 CLI：

```bash
python -m build
python -m PyInstaller --noconfirm --clean bili-hardcore.spec
```

Skill 压缩包：

```bash
cd .agents/skills
zip -r ../../dist/bili-hardcore-skill-0.2.0.zip bili-hardcore
```

GitHub Actions：

- `.github/workflows/ci.yml`：Python 3.10 / 3.12 / 3.13 / 3.14 测试
- `.github/workflows/release.yml`：推送 `v*` tag 时构建 wheel/sdist、Agent Skill 压缩包和 macOS / Linux / Windows 可执行文件


## 测试

```bash
python3 -m unittest -v
```

当前 30 个离线测试，覆盖登录轮询、配置、二维码生成、验证码、逐题作答、自动返回下一题和缓存。

## 旧版：单文件 LLM API CLI

仓库根目录的 `bili_hardcore.py` 是早期版本：由 CLI 自己调用 OpenAI 兼容的 LLM API。

```bash
python bili_hardcore.py setup
python bili_hardcore.py status
python bili_hardcore.py check
python bili_hardcore.py run
```

旧版仍保留在 wheel/sdist 和单文件可执行程序中。Skill 模式不需要 LLM API Key。

## License

MIT
