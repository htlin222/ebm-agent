# QUADAS-2 — 診斷準確度研究

來源：Whiting PF, et al. Ann Intern Med 2011;155:529-36.

判斷用語：偏差風險 `low` / `high` / `unclear`；適用性疑慮 `low` / `high` / `unclear`

| Domain | 偏差風險的關鍵問題 | 是否評適用性 |
|---|---|---|
| 1. Patient selection | 是否連續或隨機收案？是否避免病例對照設計？是否避免不當排除？ | 是：收案族群是否符合本問題的 P |
| 2. Index test | 判讀時是否不知參考標準結果？閾值是否預先設定？ | 是：檢查方式／判讀是否與本問題情境相同 |
| 3. Reference standard | 參考標準是否能正確分類目標疾病？判讀時是否不知 index test 結果？ | 是：目標疾病定義是否相同 |
| 4. Flow and timing | 兩項檢查間隔是否恰當？所有人是否接受同一參考標準？是否全部納入分析？ | 否 |

萃取：2×2 表（TP、FP、FN、TN）→ `stats_calc.py diagnostic`；
臨床應用一律以 LR + 事前機率（`stats_calc.py posttest`），不直接外推研究中的 PPV/NPV。
