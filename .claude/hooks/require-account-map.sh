#!/usr/bin/env bash
# 실매매 gate: 계좌·돈 지도(research/private/STRATEGY_STATUS.md)를 읽지 않으면 실매매 변경 금지.
# 실매매 코드는 여러 계좌·여러 전략이 돈을 같이 쓰므로 지도 없이 고치면 남의 돈을 건드린다.
# 하니스가 실행하므로 모델 망각과 무관하게 작동. jq 비의존(Git Bash에 jq 없음).
#
# 첫 인자로 동작을 나눈다. stdin은 hook JSON(session_id, tool_name, tool_input, SessionStart는 source).
# mark(PostToolUse Read): file_path가 STRATEGY_STATUS.md로 끝나면 표시.
# mark-bash(PostToolUse Bash|PowerShell): cat·sed -n·Get-Content 읽기에도 표시. sed -i·> 쓰기는 아님.
# clear(SessionStart): compact·clear·startup·resume 모두 표시 삭제 + additionalContext로 다시 읽기 유도.
# gate(PreToolUse Write|Edit|Bash|PowerShell): 표시 있으면 통과, 없으면 실매매 쓰기 대상일 때만 deny.
# 오류·stdin 없음은 통과. 항상 exit 0.
input=$(cat)
[ -z "$input" ] && exit 0

# session_id는 [A-Za-z0-9_-]만 허용. 없으면 "none".
sid=$(printf '%s' "$input" | sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
sid=$(printf '%s' "$sid" | sed 's/[^A-Za-z0-9_-]//g')
[ -z "$sid" ] && sid="none"
markdir="${TMPDIR:-/tmp}/claude-account-map"
markfile="$markdir/$sid"

# 역슬래시·이중 역슬래시를 슬래시로 바꿔 비교.
norm=$(printf '%s' "$input" | sed 's/\\\\*/\//g')

op="$1"

# STRATEGY_STATUS.md를 Read로 읽었으면 표시. 출력 없음.
if [ "$op" = "mark" ]; then
  printf '%s' "$norm" | grep -qi '"file_path"[[:space:]]*:[[:space:]]*"[^"]*research/private/STRATEGY_STATUS\.md"' || exit 0
  mkdir -p "$markdir" 2>/dev/null
  : > "$markfile" 2>/dev/null
  exit 0
fi

# cat·sed -n·Get-Content으로 읽어도 표시. sed -i·> 쓰기는 표시 안 함.
if [ "$op" = "mark-bash" ]; then
  printf '%s' "$norm" | grep -qi 'STRATEGY_STATUS\.md' || exit 0
  # grep 3.0은 -i + 다중 -e에서 죽으므로(134) -qiE 단일 패턴 사용
  printf '%s' "$norm" | grep -qiE 'cat[[:space:]]|sed[[:space:]]+-[^" ]*n|Get-Content' || exit 0
  printf '%s' "$norm" | grep -q 'sed[[:space:]]\+-[^" ]*i' && exit 0
  printf '%s' "$norm" | grep -q '>' && exit 0
  mkdir -p "$markdir" 2>/dev/null
  : > "$markfile" 2>/dev/null
  exit 0
fi

# 요약·재시작이면 다시 읽게 표시 삭제. source 값과 무관하게 항상 안내.
if [ "$op" = "clear" ]; then
  rm -f "$markfile" 2>/dev/null
  printf '%s' '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"돈·계좌·실매매 코드를 바꾸기 전에 research/private/STRATEGY_STATUS.md(계좌·돈 지도)를 먼저 읽을 것."}}'
  exit 0
fi

# 표시 있으면 통과. 없으면 실매매 쓰기 대상일 때만 deny.
if [ "$op" = "gate" ]; then
  [ -f "$markfile" ] && exit 0
  deny='{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"계좌·돈 지도를 먼저 읽을 것: research/private/STRATEGY_STATUS.md. 읽은 뒤 ①무엇을 ②어느 계좌에서 누구 돈으로 ③같이 쓰는 것에 어떤 영향이 있는지 세 줄로 사용자에게 말하고 다시 실행."}}'

  # Write|Edit: research/private/<이름>/live/ 아래(일부 제외) 또는 실매매 진입점 파일. worktree 안은 제외.
  if printf '%s' "$input" | grep -q '"tool_name"[[:space:]]*:[[:space:]]*"\(Write\|Edit\)"'; then
    printf '%s' "$norm" | grep -q '\.claude/worktrees/' && exit 0
    fp=$(printf '%s' "$norm" | sed -n 's/.*"file_path"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
    if printf '%s' "$fp" | grep -q 'research/private/[^/"]*/live/'; then
      if printf '%s' "$fp" | grep -q -e '/tests/' -e '\.bak' -e '/_staging/' -e '/_specs' -e '/days/'; then
        : # 제외 경로라 통과
      else
        printf '%s' "$deny"
        exit 0
      fi
    fi
    if printf '%s' "$fp" | grep -q -e 'etl/scripts/\(watch_engine\|toss_feed\|funding_engine\)\.py$' -e 'scripts/restart_all_servers\.ps1$'; then
      printf '%s' "$deny"
      exit 0
    fi
    exit 0
  fi

  # Bash|PowerShell: live/ + 쓰기 동작, 서버 재기동, strategy_budget reset. 읽기·애매하면 통과.
  if printf '%s' "$input" | grep -q '"tool_name"[[:space:]]*:[[:space:]]*"\(Bash\|PowerShell\)"'; then
    readpat='cat[[:space:]]\|grep[[:space:]]\|Get-Content\|Select-String\|type[[:space:]]\|ls[[:space:]]\|dir[[:space:]]\|diff[[:space:]]\|find[[:space:]]\|Get-ScheduledTask\|/query'
    if printf '%s' "$norm" | grep -q 'research/private/[^/"]*/live/'; then
      if printf '%s' "$norm" | grep -q -e '\(^\|[/" |;&]\)sed[[:space:]]\+-[^" ]*i' -e '\(^\|[/" |;&]\)cp[[:space:]]' -e '\(^\|[/" |;&]\)mv[[:space:]]' -e '\(^\|[/" |;&]\)rm[[:space:]]' -e '\(^\|[/" |;&]\)tee[[:space:]]' -e '>[^"|;&]*live/'; then
        printf '%s' "$deny"
        exit 0
      fi
      # grep 3.0은 -i + 다중 -e에서 죽으므로(134) -qiE 단일 패턴 사용
      if printf '%s' "$norm" | grep -qiE 'Set-Content|Out-File|Copy-Item|Move-Item|Remove-Item'; then
        printf '%s' "$deny"
        exit 0
      fi
    fi
    if printf '%s' "$norm" | grep -q -e 'restart_all_servers\.ps1' -e 'New ETF Servers'; then
      if printf '%s' "$norm" | grep -qi "$readpat"; then
        : # 읽기만 하면 통과
      else
        printf '%s' "$deny"
        exit 0
      fi
    fi
    if printf '%s' "$norm" | grep -q 'strategy_budget[^"]*reset'; then
      if printf '%s' "$norm" | grep -qi "$readpat"; then
        : # 읽기만 하면 통과
      else
        printf '%s' "$deny"
        exit 0
      fi
    fi
    exit 0
  fi
  exit 0
fi

exit 0
