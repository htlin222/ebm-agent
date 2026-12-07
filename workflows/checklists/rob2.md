# RoB 2 — 隨機對照試驗偏差風險

來源：Sterne JAC, et al. BMJ 2019;366:l4898.
評讀單位是「單一結果」（同一篇的不同 outcome 可能等級不同）。

判斷用語：`low` / `some_concerns` / `high` / `no_information`（僅摘要時常見）

| Domain | 關鍵問題 | 摘要中常見線索 |
|---|---|---|
| D1 Randomization process | 序列是否隨機？分派是否隱匿？基線是否平衡？ | "randomly assigned", "central/web-based randomization", "stratified" |
| D2 Deviations from intended interventions | 受試者／執行者是否盲性？偏離是否影響結果？分析是否為 ITT？ | "double-blind", "placebo-controlled", "open-label", "intention-to-treat" |
| D3 Missing outcome data | 結果資料是否近乎完整？缺失是否與結果有關？ | 失追比例、"lost to follow-up" |
| D4 Measurement of the outcome | 測量方法是否恰當？評估者是否知道分組？ | "adjudicated", "blinded endpoint committee" |
| D5 Selection of the reported result | 是否依預先登錄的計畫分析？ | 與 ClinicalTrials.gov primary outcome 比對（outcome switching） |

整體判斷：任一 domain `high` → `high`；多個 `some_concerns` 足以明顯降低信心 → `high`；
全部 `low` → `low`；其餘 → `some_concerns`。

D5 實作建議：用 `ctgov_client.py get` 取得登錄的 `primary_outcomes`，與文章摘要的 primary outcome 逐字比對。
