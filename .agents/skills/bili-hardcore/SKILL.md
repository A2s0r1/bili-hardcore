---
name: bili-hardcore
description: 通过本地命令行完成 B 站硬核会员答题流程：生成登录二维码、处理图片验证码、逐题取题并由当前会话模型选择选项。Use when the user wants to start or continue the Bilibili 硬核会员答题流程, mentions 硬核会员答题, or refers to bili-hardcore.
---

# B 站硬核会员答题

你用这个命令行工具完成答题流程。技能目录是 `$SKILL_DIR`，统一这样调用：

```bash
python3 "$SKILL_DIR/scripts/run.py" <命令>
```

每个命令都会输出一个 JSON 对象。按 JSON 里的 `status` 继续下一步。

缺少 `qrcode` 时执行：

```bash
python3 -m pip install -r "$SKILL_DIR/requirements.txt"
```

## 你要做的

1. 先查看状态：

```bash
python3 "$SKILL_DIR/scripts/run.py" status
```

如果 `logged_in` 是 `false`，就登录。

2. 登录：

```bash
python3 "$SKILL_DIR/scripts/run.py" login-start
```

把返回的 `qr_png` 展示给用户；如果当前界面不能显示图片，就把 `qr_ascii_dark_bg` 或 `qr_ascii_light_bg` 原样放进代码块发给用户。

发完二维码后结束当前回合，等用户回复“已扫码/已确认”。用户回复后再调用：

```bash
python3 "$SKILL_DIR/scripts/run.py" login-poll --wait 20
```

状态为 `pending` 就让用户继续确认；状态为 `logged_in` 就继续。

3. 开始答题：

如果状态里的 `stage` 是 `2`，直接进入第 4 步。

如果 `stage` 是 `0` 或 `1`，先调用：

```bash
python3 "$SKILL_DIR/scripts/run.py" begin --categories "知识,文史"
```

返回 `captcha_image` 时，先自己尝试识别图片里的验证码，然后提交：

```bash
python3 "$SKILL_DIR/scripts/run.py" captcha-submit --code "<验证码>"
```

如果识别不了，或者返回 `captcha_failed`，就把验证码图片给用户，让用户输入验证码，然后提交。验证码通过后，工具会直接返回第一题。

4. 逐题循环：

第一题由 `captcha-submit` 返回；恢复进度时可以先用一次 `next` 拿当前题。

从返回的 JSON 里读取 `question` 和 `options`，选择答案，然后提交：

```bash
python3 "$SKILL_DIR/scripts/run.py" answer --choice C
```

提交成功后，`answer` 会直接把下一题带回来（`status="question"`）。这时直接继续选择并调用 `answer`，不需要再单独调用 `next`。

返回 `status="finished"` 时停止，展示分数和是否通过。

## 简单规则

- 正常循环：拿到题 → `answer` → 下一题已经在返回值里 → 继续 `answer`。
- `next` 只用于开始、恢复进度，或 `answer` 返回 `status="answered"` 时取下一题。
- `cached_choice` 有值时优先用；`known_wrong_choices` 里的选项不要选。
- 每次 `answer` 返回的 `previous_answer` 里有 `correct` 和 `score`，可以用来看当前答对情况和分数。
- 返回 `too_fast` 时等 6 秒，用同一个选项重试 `answer`。
- 返回 `network_error` 或 `submit_failed` 时，等待 2 秒后调用 `next --refresh` 重新同步进度。
- `question_num` 到 100 或返回 `finished` 就结束；达到 60 分后继续答完剩余题目，现有流程没有提前交卷步骤。
- 不需要配置额外的模型 API；答案由你根据题目内容选择。

## 常用命令

```bash
python3 "$SKILL_DIR/scripts/run.py" selftest
python3 "$SKILL_DIR/scripts/run.py" status
python3 "$SKILL_DIR/scripts/run.py" login-start
python3 "$SKILL_DIR/scripts/run.py" login-poll --wait 20
python3 "$SKILL_DIR/scripts/run.py" begin --categories "知识,文史"
python3 "$SKILL_DIR/scripts/run.py" captcha-submit --code "<验证码>"
python3 "$SKILL_DIR/scripts/run.py" next
python3 "$SKILL_DIR/scripts/run.py" answer --choice C
python3 "$SKILL_DIR/scripts/run.py" result
```
