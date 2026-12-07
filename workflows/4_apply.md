# 4_apply — 證據整合與醫病共享決策（SDM）

## 目的

把評讀後的證據套用到**眼前這位病人**：換算個人化絕對效果，產出兩份文件——
給醫師的實證摘要、給病人的 SDM 衛教摘要——並通過 `verify_output` 護欄。

## 輸入

- `session_state.json`：`question`、`appraise` 輸出（含 GRADE）、`sources`。
- 病人的基線風險（若醫師有提供，或可由納入研究的對照組事件率估計）。

## 步驟

1. **確認上一步已完成**：`uv run tools/session.py require appraise`。
2. **外推性檢查**：逐項比對病人與研究族群（年齡、共病、嚴重度、劑量、比較組、追蹤長度），
   不同之處寫進「外推限制」。
3. **個人化絕對效果**：
   - 基線風險來源優先序：醫師提供的病人風險（例：已驗證的風險分數）> 納入研究的對照組事件率。
     **在報告中註明來源。**
   - 呼叫：
     ```bash
     uv run tools/stats_calc.py baseline --baseline-risk 0.121 --rr 0.86 \
       | uv run tools/session.py add-sources --label "個人化 NNT（基線＝試驗對照組）"
     ```
   - 只有 HR 時，可在事件率低時近似為 RR 使用，**但報告中必須寫明此近似**。
   - 診斷問題：用 `stats_calc.py posttest --pretest <p> --lr <LR>` 算事後機率。
4. **寫醫師版報告**（Markdown，模板見下）。規則：
   - 每個數字都要能在「本段引用的來源原文」或 stats 結果中找到；同段引用來源。
   - 相對效果必同時附絕對效果與基線風險來源。
   - 標示【證據】【推論】【未知】。
   - 引用 abstract-only 來源時加註 `(abstract only)`。
   - 結尾依序附 `SOUL.md` §7 資料來源聲明（有引用 PMID 時必附）與 §6 免責聲明全文。
5. **寫病人版 SDM 摘要**（同一份 Markdown 的後半段，或另一檔，兩者都要過護欄）：
   - 國中程度可讀；用「每 100 人中，有 X 人……」；同時呈現好處與壞處；
     列出「不治療／其他選項」；最後留給病人的問題清單（例：「對我來說最在意的是什麼？」）。
   - 不使用恐嚇或推銷語氣；不寫醫囑。
6. **執行護欄**（必做，不可略過）：
   ```bash
   uv run tools/verify_output.py report.md
   ```
   exit 3 → 依 `violations` 修正，**刪除或改寫無法追溯的內容，不得為了過關而補登來源**，重跑直到 exit 0。
7. **寫入 session**：
   ```bash
   jq -n --arg p report.md --rawfile md report.md '{report_path:$p, report_markdown:$md}' \
     | uv run tools/session.py set-step apply
   ```

## 呼叫的 tool

| tool | 用途 |
|---|---|
| `session.py require appraise` | 順序檢查 |
| `stats_calc.py baseline` / `posttest` | 個人化絕對效果／事後機率 |
| `verify_output.py` | 防幻覺硬護欄（C1–C8） |
| `session.py set-step apply` | 寫入 |

## 輸出格式（JSON schema）

`set-step apply` 的 JSON：
```json
{
  "type": "object",
  "required": ["report_path", "report_markdown"],
  "properties": {
    "report_path": {"type": "string"},
    "report_markdown": {"type": "string"},
    "verify_report": {"type": "object", "description": "verify_output.py 的 stdout（ok 必須為 true）"}
  }
}
```

醫師版 Markdown 模板：
```markdown
# 實證摘要：<一句話問題>

**問題類型**：therapy｜**PICO**：P… I… C… O…
**檢索日期**：YYYY-MM-DD｜**納入**：N 篇（醫師確認）

## Bottom line
【證據】……（效果量、CI）[PMID: ……] (abstract only)
【推論】以 <基線風險來源> 換算，ARR …，NNT …。
【未知】……

## 證據總表
| Outcome | 研究 | 效果（95% CI） | 絕對效果 | GRADE | 降級理由 |
|---|---|---|---|---|---|

## 外推限制

## 證據衝突（若有）

## 給病人的話（SDM）
每 100 位像您這樣的人……

## 參考文獻
1. 第一作者 et al. 標題. 期刊. 年份. PMID: ……

> 文獻書目與摘要資料：Courtesy of the U.S. National Library of Medicine（PubMed）。試驗登錄資料來自 ClinicalTrials.gov。
> 本內容反映檢索當下的資料，可能不是 NLM 最新版本；NLM 與 NCBI 未審閱或背書本工具及其內容。
> NCBI 免責與版權聲明：https://www.ncbi.nlm.nih.gov/home/about/policies/

> 本內容為實證文獻整理之決策輔助資訊，不構成醫療建議或醫囑。
> 臨床決策應由具執照之醫療人員依病人個別狀況判斷。
```

## 中斷點

無強制中斷點；但報告交付醫師即視為等待人工判讀，Agent 不自行做臨床決定。

## 失敗處理

| 狀況 | 處理 |
|---|---|
| `verify_output` C1/C2（引用不存在／未納入） | 刪除該引用與其支持的陳述。 |
| C3（數字無法追溯） | 確認數字是否來自同段引用的來源；衍生數字改由 `stats_calc` 計算；仍無法追溯就刪除。 |
| C4 / C5 | 補上 `(abstract only)` 標註／免責聲明。 |
| C6（直接醫囑） | 改寫為「證據支持在 [族群] 考慮 X」。 |
| C7（PHI） | 刪除識別子；檢查是否誤用了未去識別化的原始輸入。 |
| C8（NLM 來源標示） | 補上 `SOUL.md` §7 資料來源聲明全文。 |
| 證據不足以回答 | 直接寫「目前檢索結果無法回答此問題」與缺口，不用一般知識補位。 |
