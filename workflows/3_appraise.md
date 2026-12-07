# 3_appraise — 依問題類型評讀

## 目的

對醫師確認納入的每一篇研究，以**對應問題類型的工具**做偏差風險評讀，萃取結果數字，
再依 GRADE 給出每個結果的證據確定性。

## 輸入

- `session_state.json`：`question_type`、`acquire.included`、`sources`（原文）。
- `workflows/checklists/` 中對應的檢核表。

## 步驟

1. **確認上一步已通過**：`uv run tools/session.py require acquire`（exit 3 → 停止）。
2. **依研究設計載入檢核表**（只讀需要的那份，節省 context）：

   | 研究設計 | 檢核表 |
   |---|---|
   | RCT（therapy） | `checklists/rob2.md` |
   | 診斷準確度研究（diagnosis） | `checklists/quadas2.md` |
   | 預後世代研究（prognosis） | `checklists/quips.md` |
   | 非隨機介入／暴露研究（etiology、therapy 的觀察性證據） | `checklists/robins.md` |
   | 系統性回顧／統合分析（任何類型） | `checklists/amstar2.md` |

3. **逐篇評讀（map，一次一篇）**：
   - 每個 domain 給判斷，並附 `support_quote`：**從該篇摘要逐字複製**的句子片段。
     工具會比對原文，改寫、翻譯、合併句子都會被攔下（exit 3）。
   - 摘要沒有資訊 → 判斷填 `no_information`，`support_quote` 留空。**不要從記憶補齊全文內容。**
   - 萃取結果：每個 outcome 的組別事件數／總數、效果量與 CI，**逐字**取自摘要（數字原樣字串）。
4. **計算衍生數字**：凡是 ARR、NNT、RR、OR、LR、post-test probability，一律呼叫：
   ```bash
   uv run tools/stats_calc.py therapy --control-events 282 --control-total 2333 \
       --exp-events 490 --exp-total 4687 \
     | uv run tools/session.py add-sources --label "<study> <outcome>"
   ```
   在評讀輸出中以 `stats_ref`（例 `S1`）指向結果，**不要在文字中重寫計算過程**。
   只有 HR 沒有事件數 → 不算 NNT，留到 `4_apply` 用基線風險換算。
5. **跨研究整合（reduce）與 GRADE**：每個 outcome 一列：
   - 起始等級：RCT = High；觀察性研究 = Low。
   - 降級（各 0 / −1 / −2，必須寫理由）：risk of bias、inconsistency、indirectness、imprecision、publication bias。
   - 升級（僅觀察性研究）：large effect、dose-response、residual confounding 只會削弱效果。
   - 結論衝突時依 `SOUL.md` §2 順序權衡，並把衝突寫在 `conflicts`。
6. **寫入 session**：`uv run tools/session.py set-step appraise < appraise_output.json`

## 呼叫的 tool

| tool | 用途 |
|---|---|
| `session.py require acquire` | 中斷點檢查 |
| `stats_calc.py` | 所有衍生數字 |
| `session.py add-sources` | stats 結果入庫 |
| `session.py set-step appraise` | 寫入；自動驗證 support_quote 與納入清單 |

## 輸出格式（JSON schema）

```json
{
  "type": "object",
  "required": ["studies", "grade"],
  "properties": {
    "studies": {"type": "array", "items": {
      "type": "object",
      "required": ["ref", "design", "tool", "domains", "overall"],
      "properties": {
        "ref": {"type": "string", "description": "PMID 或 NCT 編號，必須在納入清單內"},
        "design": {"type": "string"},
        "tool": {"enum": ["RoB 2", "QUADAS-2", "QUIPS", "ROBINS-I", "ROBINS-E", "AMSTAR 2"]},
        "text_scope": {"enum": ["abstract_only", "full_text"]},
        "domains": {"type": "array", "items": {
          "type": "object",
          "required": ["name", "judgment"],
          "properties": {
            "name": {"type": "string"},
            "judgment": {"type": "string", "description": "使用該工具的官方等級用語"},
            "support_quote": {"type": "string", "description": "原文逐字片段"},
            "rationale": {"type": "string"}
          }}},
        "overall": {"type": "string"},
        "results": {"type": "array", "items": {"type": "object", "properties": {
          "outcome": {"type": "string"},
          "groups": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "events": {"type": "string"}, "total": {"type": "string"}}}},
          "effect": {"type": "object", "properties": {
            "measure": {"enum": ["RR", "OR", "HR", "MD", "SMD", "sensitivity", "specificity", "LR+", "LR-", "other"]},
            "value": {"type": "string"}, "ci_low": {"type": "string"}, "ci_high": {"type": "string"},
            "quote": {"type": "string"}}},
          "stats_ref": {"type": "string"}}}}
      }}},
    "grade": {"type": "array", "items": {
      "type": "object",
      "required": ["outcome", "certainty", "downgrades"],
      "properties": {
        "outcome": {"type": "string"},
        "studies": {"type": "array", "items": {"type": "string"}},
        "starting_level": {"enum": ["high", "low"]},
        "downgrades": {"type": "object", "properties": {
          "risk_of_bias": {"$ref": "#/$defs/step"}, "inconsistency": {"$ref": "#/$defs/step"},
          "indirectness": {"$ref": "#/$defs/step"}, "imprecision": {"$ref": "#/$defs/step"},
          "publication_bias": {"$ref": "#/$defs/step"}}},
        "upgrades": {"type": "array", "items": {"type": "string"}},
        "certainty": {"enum": ["high", "moderate", "low", "very_low"]}
      }}},
    "conflicts": {"type": "array", "items": {"type": "string"}}
  },
  "$defs": {"step": {"type": "object", "properties": {
    "change": {"enum": [0, -1, -2]}, "reason": {"type": "string"}}}}
}
```

## 中斷點

無強制中斷點。但若出現下列情況，**主動停下詢問**醫師是否繼續：
- 所有納入研究的整體偏差風險皆為 high / critical。
- 只剩 `abstract_only` 且關鍵 domain 全為 `no_information`。

## 失敗處理

| 狀況 | 處理 |
|---|---|
| `set-step appraise` exit 3（support_quote 對不回原文） | 重新從 `session.py show` 複製原句；找不到就改為 `no_information`。 |
| `set-step appraise` exit 3（評讀了未納入研究） | 刪除該篇。要納入需回 `2_acquire` 重新經醫師確認。 |
| `stats_calc.py` exit 1 | 檢查輸入（事件數 > 總數、比例超出 0–1）。數字有疑義就不算，標註缺口。 |
| 摘要未報告事件數 | 只記錄原文的效果量，不反推事件數。 |
