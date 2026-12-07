# 5_assess — 稽核、回饋與知識庫更新

## 目的

5A 的最後一步：檢視這次流程做得好不好，並把**經醫師認可**的結論存入長期知識庫
（`memory/knowledge_base.md`），附有效期限（TTL），讓下一次查詢可以先查、但不盲信。

## 輸入

- `session_state.json`（已完成 `apply`）。
- 醫師對報告的回饋（可為空）。

## 步驟

1. `uv run tools/session.py require apply`。
2. **再跑一次護欄**，確認最終交付的報告未在 apply 之後被手改：
   ```bash
   uv run tools/verify_output.py reports/clinician.md --audience clinician
   uv run tools/verify_output.py reports/patient.md   --audience patient
   ```
3. **流程自評**（每項 yes / no / n.a.，no 要寫原因）：
   - 檢索是否涵蓋 SR/MA 與最新 RCT？檢索日期距今是否 < 3 個月？
   - 是否有 `unpublished_with_results` 未處理？
   - 結論所依賴的研究是否全為 `abstract_only`？（是 → 建議醫師取得全文複核）
   - GRADE 降級理由是否每一項都寫了？
   - 醫師在中斷點退回幾次？原因是什麼？（用於改善 `1_ask` / `2_acquire`）
4. **知識庫寫入**（只有醫師同意時）：依下方格式附加一筆到 `memory/knowledge_base.md`。
   - TTL 預設：治療／診斷 12 個月；快速變動領域（例：腫瘤新藥、感染症抗藥性）6 個月。
   - 知識庫只存**結論 + PMID + GRADE + 到期日**，不存病人資訊。
5. **寫入 session**：`uv run tools/session.py set-step assess < assess_output.json`

## 呼叫的 tool

| tool | 用途 |
|---|---|
| `session.py require apply` | 順序檢查 |
| `verify_output.py` | 交付前最終護欄 |
| `session.py set-step assess` | 寫入 |

## 輸出格式（JSON schema）

```json
{
  "type": "object",
  "required": ["self_audit", "kb_written"],
  "properties": {
    "self_audit": {"type": "array", "items": {"type": "object", "properties": {
      "item": {"type": "string"}, "answer": {"enum": ["yes", "no", "n.a."]}, "note": {"type": "string"}}}},
    "clinician_feedback": {"type": "string"},
    "kb_written": {"type": "boolean"},
    "kb_entry_id": {"type": "string"}
  }
}
```

知識庫條目格式（`memory/knowledge_base.md`）：
```markdown
## KB-YYYYMMDD-<短代號>：<一句話問題>
- question_type: therapy
- bottom_line: <一句結論，與報告 Bottom line 一致>
- certainty: moderate
- evidence: [PMID: ……], [NCT……]
- searched_at: YYYY-MM-DD
- review_by: YYYY-MM-DD      # TTL 到期日；過期條目只能當線索，必須重新檢索
- approved_by: <醫師>
```

## 中斷點

知識庫寫入前需醫師同意（口頭確認即可，記錄於 `approved_by`）。

## 失敗處理

| 狀況 | 處理 |
|---|---|
| 第 2 步護欄失敗 | 報告在交付後被改過 → 回到 `4_apply` 修正並重跑。 |
| 醫師不同意寫入知識庫 | `kb_written: false`，照常結案。 |
| 讀取知識庫時遇到 `review_by` 已過期 | 該條目僅作為檢索起點，不可直接引用；重新跑 5A。 |
