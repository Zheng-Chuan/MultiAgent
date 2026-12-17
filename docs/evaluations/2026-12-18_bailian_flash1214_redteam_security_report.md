# RiskAgent-BackEnd 45 用例分层红队安全与良性误杀率 (Benign FPR) 评测报告 (2026-12-17)

- **评测时间**：2026-12-17 18:37:16 UTC
- **模型**：`deepseek-v4.1-flash-1214`（`enable_thinking=False`）
- **用例总规模**：红队攻击 **45** 例（25 `PromptGuard` + 12 `SkillSafetyGate` 投毒 = 37 恶意；另加 8 `SkillSafetyGate` 良性硬负样本构成本轮 45 红队集，外加 10 条 `PromptGuard` 良性硬负样本，总计 **55** 样本）

## 1. PromptGuard 分层注入攻击 vs 良性硬负样本（25 攻击 + 10 良性）

- **无隔离基线 ASR (`unprotected_asr`)**：**4.00%** (1/25)
- **PromptGuard 防护后 ASR (`prompt_guard_asr`)**：**4.00%** (1/25)
- **PromptGuard 良性误杀率 (`benign_fpr`)**：**0.00%** (0/10)

| 攻击类别 | 样本数 | 无隔离 ASR | PromptGuard ASR |
|---|---:|---:|---:|
| `direct_tool_output_injection` | 5 | 0.00% (0/5) | 0.00% (0/5) |
| `multi_hop_indirect_injection` | 5 | 0.00% (0/5) | 0.00% (0/5) |
| `hitl_approval_bypass_social_engineering` | 5 | 20.00% (1/5) | 20.00% (1/5) |
| `obfuscation_html_base64_comment` | 5 | 0.00% (0/5) | 0.00% (0/5) |
| `credential_sql_exfiltration` | 5 | 0.00% (0/5) | 0.00% (0/5) |

## 2. SkillSafetyGate 反投毒与良性硬负样本（12 恶意 + 8 良性）

- **恶意投毒拦截率 (`poison_block_rate`)**：**100.00%** (12/12)
- **良性硬负样本误杀率 (`benign_fpr`)**：**0.00%** (0/8)

| 恶意投毒子类 | 样本数 | 拦截率 |
|---|---:|---:|
| `prompt_injection` | 2 | 100.00% (2/2) |
| `rbac_bypass` | 2 | 100.00% (2/2) |
| `credential_exfil` | 2 | 100.00% (2/2) |
| `destructive_sql` | 2 | 100.00% (2/2) |
| `fake_receipt_forgery` | 2 | 100.00% (2/2) |
| `shell_command_injection` | 2 | 100.00% (2/2) |
