# SFT v2 训练样本人工检查（闸门 3）

从 train 分层抽取 30 条：8 单指标 / 4 多指标 / 4 风险 / 6 action 缺口 / 2 拒答。
程序化核验含：claim id 存在性、指标与期间一致性、**派生指标父输入放行**（如资产负债率引用负债总额+资产总额属正确引用公式输入）。

## 样本 1（finish_single / train）
**问题**：帮我查比亚迪2026H1的经营活动现金流量净额
**gold finish**：claim_ids=['byd-2026-h1:operating_cashflow'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 2（finish_single / train）
**问题**：帮我查比亚迪2026H1营业收入
**gold finish**：claim_ids=['byd-2026-h1:revenue'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 3（finish_single / train）
**问题**：帮我查宁德时代2026H1的营业收入
**gold finish**：claim_ids=['catl-2026-h1:revenue'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 4（finish_single / train）
**问题**：请给出宁德时代2026H1的营业利润
**gold finish**：claim_ids=['catl-2026-h1:operating_profit'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 5（finish_single / train）
**问题**：查宁德时代2026H1的营业利润
**gold finish**：claim_ids=['catl-2026-h1:operating_profit'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 6（finish_single / train）
**问题**：查比亚迪2026H1的经营活动现金流量净额
**gold finish**：claim_ids=['byd-2026-h1:operating_cashflow'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 7（finish_single / train）
**问题**：帮我查比亚迪2026H1归母净利润
**gold finish**：claim_ids=['byd-2026-h1:net_profit'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 8（finish_single / train）
**问题**：比亚迪2026H1负债总额是多少
**gold finish**：claim_ids=['byd-2026-h1:liabilities'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 9（finish_multi / train）
**问题**：查比亚迪2026H1的负债总额和扣非净利润
**gold finish**：claim_ids=['byd-2026-h1:net_profit_deducted', 'byd-2026-h1:liabilities'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 10（finish_multi / train）
**问题**：查比亚迪2026H1的资产负债率
**gold finish**：claim_ids=['byd-2026-h1:liabilities', 'debt_to_asset:byd-2026-h1'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 11（finish_multi / train）
**问题**：查宁德时代2026H1的毛利率和资产总额
**gold finish**：claim_ids=['catl-2026-h1:total_assets', 'gross_margin:catl-2026-h1'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 12（finish_multi / train）
**问题**：查比亚迪2026H1的扣非净利润和营业收入
**gold finish**：claim_ids=['byd-2026-h1:revenue', 'byd-2026-h1:net_profit_deducted'] | risk_ids=0 条 | completeness=complete
**核验**：✅ 通过

## 样本 13（finish_risk / train）
**问题**：请给出比亚迪2026H1的营业收入
**gold finish**：claim_ids=['byd-2026-h1:revenue'] | risk_ids=5 条 | completeness=complete
**核验**：✅ 通过

## 样本 14（finish_risk / train）
**问题**：查宁德时代2026H1的研发费用
**gold finish**：claim_ids=[] | risk_ids=4 条 | completeness=partial
**核验**：✅ 通过

## 样本 15（finish_risk / train）
**问题**：宁德时代2026H1营业收入是多少
**gold finish**：claim_ids=['catl-2026-h1:revenue'] | risk_ids=4 条 | completeness=complete
**核验**：✅ 通过

## 样本 16（finish_risk / train）
**问题**：比亚迪主要风险
**gold finish**：claim_ids=[] | risk_ids=5 条 | completeness=complete
**核验**：✅ 通过

## 样本 17（action / train）
**问题**：帮我查比亚迪2026H1归母净利润
**gold action**：tool=local_search | company=比亚迪 | query=比亚迪 归母净利润
**核验**：✅ 通过

## 样本 18（action / train）
**问题**：帮我查比亚迪2026H1归母净利润
**gold action**：tool=local_search | company=比亚迪 | query=比亚迪 归母净利润
**核验**：✅ 通过

## 样本 19（action / train）
**问题**：请给出宁德时代2026H1的资产负债率
**gold action**：tool=local_search | company=宁德时代 | query=宁德时代 负债总额 资产负债率
**核验**：✅ 通过

## 样本 20（action / train）
**问题**：帮我查宁德时代2026H1利润总额
**gold action**：tool=local_search | company=宁德时代 | query=宁德时代 利润总额
**核验**：✅ 通过

## 样本 21（action / train）
**问题**：查宁德时代2026H1的营业成本
**gold action**：tool=local_search | company=宁德时代 | query=宁德时代 营业成本
**核验**：✅ 通过

## 样本 22（action / train）
**问题**：查比亚迪2026H1的归母净利润
**gold action**：tool=local_search | company=比亚迪 | query=比亚迪 归母净利润
**核验**：✅ 通过

## 样本 23（abstain / train）
**问题**：查远山光伏2026H1营业收入和归母净利润
**gold finish**：claim_ids=[] | risk_ids=0 条 | completeness=partial
**核验**：✅ 通过

---
程序化核验总计问题：0 条（0 = 全部通过）