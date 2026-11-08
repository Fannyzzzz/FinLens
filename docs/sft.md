# SFT：FinLens 决策 LoRA（0.5B，可复现实验）

> 目的：验证“Agent 的工具决策/证据选择协议可以被小模型学会”，并为 base vs tuned 提供可复现对照。
> 它不替换线上模型：线上仍用 Chat Completions hosted 模型；本地 0.5B 是离线实验对象。

## 1. 任务定义

只训**决策**，不训回答。输入是 `ModelInput` packet（系统提示 + 问题 + 证据目录 + 覆盖表），输出只有两种 JSON：

- `finish`：从证据目录选 `claim_ids/risk_ids` + `completeness/reason`
- `action`：覆盖表有缺口时的定向补查（tool + company + query）

`clarify`（公司/指标歧义）由解析器代码决定，不在训练范围；意图守卫是另一个 prompt，也未混入。

## 2. 数据（规则标注，非模型自举）

```bash
python3 scripts/build_sft_dataset.py --out runs/sft
```

- 题目模板：真实语料里的每条事实 × 期间 × 5 种问法；多指标组合；风险题；缺口题
- gold decision 由确定性规则生成：按问题指标/期间过滤 `Fact`；风险按主题过滤；无证据且未尝试过工具 → gold 是 `action`
- 缺口样本：注入工具故障（`faults={"local_financials":["empty"],...}`），逼模型学会发起补查
- 每 template×top_k(3/5/8) 变体都跑一次真实 Gather，packet 来自真实语料

| split | 样本 | finish | action | abstain |
|---|---:|---:|---:|---:|
| train | 259 | 216 | 42 | 1 |
| dev | 73 | 57 | 13 | 3 |
| test | 61 | 48 | 9 | 4 |

切分按（题型, 公司, 期间, 指标）整组哈希，**同一组合不会跨 split 泄漏**；test 强制包含 action/gap 组。

## 3. 训练

```bash
python3 scripts/train_lora.py --epochs 3 --save-every 5 --eval-every 10 --patience 2
```

| 项 | 值 |
|---|---|
| 基座 | Qwen2.5-0.5B-Instruct（本地 `.finlens/models/`） |
| 方法 | LoRA r=16, α=32, dropout=0.05；q/k/v/o + gate/up/down |
| 可训参数 | 8.80M / 502.83M（1.75%） |
| loss | 只对 assistant token（prefix labels=-100） |
| 优化 | AdamW lr=1e-4, cosine, warmup 5%, grad clip 1.0, batch 1 × accum 8 |
| 精度/设备 | fp16, MPS（Apple M4 16GB）+ 梯度检查点 |
| action 过采样 | ×2 |
| 存档 | 每 5 步可续训 checkpoint（adapter+optimizer+scheduler+进度），保留最近 2 份；dev 最优单独存 `adapter-best/` |
| 早停 | 每 10 步在 8 条混合 dev 上评估；连续 2 次无提升即停 |

### 实际运行（2026-11-07）

- dev 分数在**第 10 步（第一次评估）即 1.0**，之后两次评估无提升 → 早停触发
- 实际训练 30/114 步，耗时 58 分钟（MPS + 梯度检查点，每步约 100–120s）
- 训练 loss：1.50（step 1）→ 0.016（step 10）→ 0.0003（step 30）

## 4. 评估（61 条留出 test，greedy，fp16）

```bash
python3 scripts/eval_decision.py --split runs/sft/test.jsonl --out runs/sft/eval_report.json
```

| 指标 | base | tuned |
|---|---:|---:|
| JSON 合法率 | 1.6% (1/61) | **88.5% (54/61)** |
| action 样本数 | 9 | 9 |
| 工具选择准确率 | 0% | **100% (9/9)** |
| 公司名准确率 | 0% | **100%**（跟随 packet 提供的标准公司键；600519→贵州茅台的代码归一由 Resolver 完成，见下） |
| query F1 | 0.0 | 0.697 |
| claim F1 | 0.0 | **0.782** |
| risk F1 | 0.0 | 0.750 |
| completeness 准确率 | 0% | **78.9%** |
| 生成延迟（192 token 预算） | 9.76s | **4.35s**（输出短且会停） |

口径：解析失败的输出 claim/risk/completeness 一律记 0（不按“双空=全对”计）；F1 基于集合交集。把生成预算提到 256 token 后 7 条失败依旧（json_rate 不变），排除截断因素。

### 失败模式（tuned，7 条解析失败 = 真实 schema 缺陷）

- 3 条多指标题（“负债总额和归母净利润”）输出缺 `risk_ids` 键 → Schema 校验拒绝
- 1 条输出既无 `action` 也无 `finish` 键
- 3 条本地无数据题（华锡/600519）选错渠道
- 另有 5 条 finish claim F1<1：多指标漏选/多选，或本地无数据题选错 ID

改进方向都在数据侧：补多指标必须带全键的样本、补无数据题应走 `action` 或 `abstain` 的样本——不是解码参数问题。

## 4.1 关于“公司名 100%”的准确解释

600519→贵州茅台的归一是 **Resolver 代码**在 packet 进入模型前完成的（本地别名/股票代码表）。模型学到的是：问题原文与 packet 字段不一致时，**以 packet 的结构化 `company` 字段为准**发起补查——这是真实学到的行为（base 无法做到任何合法输出），但不是“模型懂股票代码”。不要在面试中把这一条说成模型具备实体归一能力。

## 5. 已知边界（诚实版）

- 数据量小（393 条）且模板重复度高；dev 8 条全对即早停，**不能据此声称 0.5B 达到线上模型水平**——线上 hosted 模型的价值在开放语义与纠错泛化，本实验只证明“协议与选择可学”
- dev 早停分数 1.0 是 8 条小样本；test 61 条的 claim F1 0.782 才是真实水平
- 训练/评估都在 fp16 + MPS 上做，未做超参扫描；lr=5e-5、更多缺口数据、1.5B 是后续可试项
- `environment_feedback` 不进当前步 prompt（防未来泄漏）；失败动作不作为 SFT 正例

## 6. 在别的机器（如 5070）复现

```bash
pip install torch transformers peft          # torch 装 CUDA 版
python3 scripts/build_sft_dataset.py --out runs/sft     # 或直接复制 runs/sft/*.jsonl
python3 scripts/train_lora.py --epochs 3 --dtype bf16   # 脚本自动识别 cuda
python3 scripts/eval_decision.py --split runs/sft/test.jsonl --out runs/sft/eval_report.json
```

中断后 `--resume` 从最新 checkpoint 继续；显存 ≥8GB 即可跑 0.5B，1.5B 把 `--model` 换成对应路径即可。
