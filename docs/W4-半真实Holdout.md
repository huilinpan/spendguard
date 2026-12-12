# W4 半真实 Holdout

> 生成时间：2026-12-09 06:52 ｜ 合同 3 份 ｜ 用例 45 条
>
> **合同侧真实**（金额/日期/主体/条款原文与页码人工核定，来自公开政府采购合同 PDF）；
> **单据侧合成**（采购订单/收货单/发票/付款申请按合同金额构造）。

## 一、总览

| 指标 | 值 |
|---|---|
| 用例全部正确 | **45/45** |
| 正常组误报 | 0/3 |
| 证据页码命中 | 12/12 |

## 二、真实合同清单

| 合同 | 来源 PDF | 编号 | 金额 | 签约日 | 付款条款页 | 备注 |
|---|---|---|---|---|---:|---|
| RC-01 | `fujian_frame_goods.pdf` | HW-ZJXD-032209 | 23,800.00 | 2025-11-06 | 3 | 付款方式为空白表单，真实合同未填；payment_terms 为合成 |
| RC-02 | `sichuan_chengdu_lease.pdf` | N5101012025001867-1 | 4,687,000.00 | 2025-11-12 | 2 | 真实付款条款：开票后 10 日内付 100% |
| RC-03 | `sichuan_scgov_lease.pdf` | N5100012024003245-1 | 997,000.00 | 2024-12-31 | 3 | 真实合同自身存在不一致：付款计划 1,020,000 ≠ 合同总额 997,000 |

## 三、逐条

| 用例 | 异常 | 期望 | 实际 | 证据页 | 结果 |
|---|---|---|---|---|---|
| `RC-01-N` | 正常 | normal | normal | - | ✅ |
| `RC-01-01` | supplier_mismatch | supplier_mismatch | supplier_mismatch | - | ✅ |
| `RC-01-02` | currency_mismatch | currency_mismatch | currency_mismatch | - | ✅ |
| `RC-01-03` | contract_expired | contract_expired | contract_expired | - | ✅ |
| `RC-01-04` | time_order_violation | time_order_violation | time_order_violation | - | ✅ |
| `RC-01-05` | duplicate_payment | duplicate_payment | duplicate_payment | - | ✅ |
| `RC-01-06` | missing_acceptance | missing_acceptance | missing_acceptance | 3 | ✅ |
| `RC-01-07` | qty_mismatch | qty_mismatch | qty_mismatch | - | ✅ |
| `RC-01-08` | amount_mismatch | amount_mismatch | amount_mismatch | 3 | ✅ |
| `RC-01-09` | cumulative_over_contract | cumulative_over_contract | cumulative_over_contract | 3 | ✅ |
| `RC-01-10` | payment_term_violation | payment_term_violation | payment_term_violation | 3 | ✅ |
| `RC-01-11` | buyer_mismatch | buyer_mismatch | buyer_mismatch | - | ✅ |
| `RC-01-12` | over_invoice_amount | over_invoice_amount | over_invoice_amount | - | ✅ |
| `RC-01-13` | split_payment | split_payment | split_payment | - | ✅ |
| `RC-01-14` | payee_mismatch | payee_mismatch | payee_mismatch | - | ✅ |
| `RC-02-N` | 正常 | normal | normal | - | ✅ |
| `RC-02-01` | supplier_mismatch | supplier_mismatch | supplier_mismatch | - | ✅ |
| `RC-02-02` | currency_mismatch | currency_mismatch | currency_mismatch | - | ✅ |
| `RC-02-03` | contract_expired | contract_expired | contract_expired | - | ✅ |
| `RC-02-04` | time_order_violation | time_order_violation | time_order_violation | - | ✅ |
| `RC-02-05` | duplicate_payment | duplicate_payment | duplicate_payment | - | ✅ |
| `RC-02-06` | missing_acceptance | missing_acceptance | missing_acceptance | 2 | ✅ |
| `RC-02-07` | qty_mismatch | qty_mismatch | qty_mismatch | - | ✅ |
| `RC-02-08` | amount_mismatch | amount_mismatch | amount_mismatch | 2 | ✅ |
| `RC-02-09` | cumulative_over_contract | cumulative_over_contract | cumulative_over_contract | 2 | ✅ |
| `RC-02-10` | payment_term_violation | payment_term_violation | payment_term_violation | 2 | ✅ |
| `RC-02-11` | buyer_mismatch | buyer_mismatch | buyer_mismatch | - | ✅ |
| `RC-02-12` | over_invoice_amount | over_invoice_amount | over_invoice_amount | - | ✅ |
| `RC-02-13` | split_payment | split_payment | split_payment | - | ✅ |
| `RC-02-14` | payee_mismatch | payee_mismatch | payee_mismatch | - | ✅ |
| `RC-03-N` | 正常 | normal | normal | - | ✅ |
| `RC-03-01` | supplier_mismatch | supplier_mismatch | supplier_mismatch | - | ✅ |
| `RC-03-02` | currency_mismatch | currency_mismatch | currency_mismatch | - | ✅ |
| `RC-03-03` | contract_expired | contract_expired | contract_expired | - | ✅ |
| `RC-03-04` | time_order_violation | time_order_violation | time_order_violation | - | ✅ |
| `RC-03-05` | duplicate_payment | duplicate_payment | duplicate_payment | - | ✅ |
| `RC-03-06` | missing_acceptance | missing_acceptance | missing_acceptance | 3 | ✅ |
| `RC-03-07` | qty_mismatch | qty_mismatch | qty_mismatch | - | ✅ |
| `RC-03-08` | amount_mismatch | amount_mismatch | amount_mismatch | 3 | ✅ |
| `RC-03-09` | cumulative_over_contract | cumulative_over_contract | cumulative_over_contract | 3 | ✅ |
| `RC-03-10` | payment_term_violation | payment_term_violation | payment_term_violation | 3 | ✅ |
| `RC-03-11` | buyer_mismatch | buyer_mismatch | buyer_mismatch | - | ✅ |
| `RC-03-12` | over_invoice_amount | over_invoice_amount | over_invoice_amount | - | ✅ |
| `RC-03-13` | split_payment | split_payment | split_payment | - | ✅ |
| `RC-03-14` | payee_mismatch | payee_mismatch | payee_mismatch | - | ✅ |

## 四、真实数据带来的三个观察

1. **大金额不影响判定**：4,687,000.00 这种量级下 `Decimal` 与 0.01 容差仍然正确，没有浮点漂移；
2. **真实条款是表格/表单文本**：付款方式在 PDF 里是「期次 支付金额 计划支付日期 收款人 支付说明」的表格行，系统仍能引用到正确页码，报告可读性没被拖垮；
3. ~~**真实合同自己就不一致**：RC-03 的付款计划写 1,020,000，合同总额却是 997,000~~ → **2026-12-12 更正**：复查原文后发现 997,000 是**明细行单价**，合同总价（合计金额人民币大写：壹佰零贰万元整）是 **1,020,000**。原结论建立在一处标注错误上，撤回。`PaymentTerm` 缺少计划金额字段这个建模缺口仍然成立，继续留在 backlog。

## 五、局限

- 合同只有 3 份，且都是政府采购模板，条款结构单一；
- 单据侧全为合成，真实发票/收货单没有公开可用的样本；
- 因真实合同不写税率，`tax_rate_mismatch` 在 holdout 中被跳过（合同未约定税率时引擎本就不判，这是设计而非缺陷）；
- 条款只有「付款」「验收」两类，数量/时序类异常取证时拉不到条款。
