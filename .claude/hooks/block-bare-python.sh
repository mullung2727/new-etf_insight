#!/usr/bin/env bash
# PreToolUse(Bash) gate: etl 프로젝트는 맨몸 python 금지 → `uv run python` 강제.
# 메모리 feedback_use_uv_python. 하니스가 실행하므로 모델 망각과 무관하게 작동.
# jq 비의존(Git Bash에 jq 없음) — stdin 전체를 sed/grep, 출력은 printf.
#
# 차단: bare `python` / `python3` / `python3.13` / `python.exe` 실행.
# 예외(허용): `uv run python`, 경로 포함 `.venv/Scripts/python(.exe)`(운영 스케줄러),
#            `py -N.N`(Windows 런처, 별도 바이너리), `.claude/skills/` 스탠드얼론 스크립트.
#
# 추가 차단: 저장소 루트엔 pyproject.toml 이 없어 `uv run python` 이 시스템 Python(sklearn 등 없음)을 잡는다.
#   cwd 가 etl/ 가 아니고 명령에 `cd …etl` 도 `--project …etl` 도 없으면 `uv run … python` 차단.
# LANG 이 비면 `grep -P` 가 오류(rc 2)를 내고 그대로 통과돼 훅이 무력화됐다(2026-12-31)
export LC_ALL=C.UTF-8
input=$(cat)
[ -z "$input" ] && exit 0

# 빈 입력 python 차단: Python 3.14 가 대화형 실패를 무한 반복해 CPU 코어 하나를 다 씀
if printf '%s' "$input" | grep -Pq 'python([0-9.]*|\.exe)?(?:(?!\\n).)*?<<-?[ \t]*(\\"|\x27)?([A-Za-z0-9_]+)(\\"|\x27)?(?:(?!\\n).)*\\n\3(\\n|")' \
  || printf '%s' "$input" | grep -Pq 'python([0-9.]*|\.exe)?( +(-X( +[^ ]+)?|-[uBIEsSi]+))*( +-)? *0? *< *(\\"|\x27)?/dev/null'; then
  printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"빈 입력으로 python 실행 금지 — Python 3.14 가 오류를 무한 반복해 CPU 를 다 씀. 코드를 넣거나 -c/스크립트 파일로 실행."}}'
  exit 0
fi

cwd=$(printf '%s' "$input" | sed -nE 's#.*"cwd" *: *"([^"]*)".*#\1#p')
# uv run 직전의 "마지막" cd 만 본다 (cd etl && cd .. && uv run 우회 차단). cd 는 명령 맨 앞·구분자 뒤일 때만 cd 로 인정.
before_uv=$(printf '%s' "$input" | sed -E 's#uv run.*##')
last_cd=$(printf '%s' "$before_uv" | grep -oE '("command" *: *"|(&&|;|\|\|) *)cd +[^ ;&|"]+' | tail -1)
if [ -n "$last_cd" ]; then
  in_etl=$(printf '%s' "$last_cd" | grep -Eq 'etl[/\\]*$' && echo 1)
else
  in_etl=$(printf '%s' "$cwd" | grep -Eq '[/\\]etl[/\\]*$' && echo 1)
fi
if printf '%s' "$input" | grep -Eq 'uv run( +-[^ ]+( +[^- ][^ ]*)?)* +python' \
  && [ -z "$in_etl" ] \
  && ! printf '%s' "$input" | grep -Eq 'uv run [^;&|"]*--project[ =][^ ;&|"]*etl[^;&|"]* python'; then
  # --project 는 같은 uv run 구간일 때만 인정
  printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"저장소 루트 uv run python = 시스템 Python(sklearn 등 없음). etl 환경 사용: `cd etl && PYTHONPATH=.. uv run python ...` (research 모듈은 -m research.private.xxx 형태)."}}'
  exit 0
fi

# 허용 형태를 placeholder(@OK@)로 치환해 시야에서 제거
scrubbed=$(printf '%s' "$input" \
  | sed -E 's#uv run( +-[^ ]+( +[^- ][^ ]*)?)* +python#@OK@#g' \
  | sed -E 's#py -[0-9]+\.[0-9]+#@OK@#g' \
  | sed -E 's#[^ "]*\.venv[/\\]+[Ss]cripts[/\\]+python(\.exe)?#@OK@#g' \
  | sed -E 's#(PYTHONIOENCODING=[^ ]+ +)?python[0-9.]* +[^ "]*\.claude[/\\]+skills[/\\]+[^ "]+#@OK@#g')

# 잔존 bare python 토큰 탐지 (명령 시작·구분자·할당·따옴표 뒤 단독 python)
if printf '%s' "$scrubbed" | grep -Pq '(^|[[:space:];&|()`="\x27])python([0-9.]*|\.exe)?([[:space:]"\x27]|$)'; then
  printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"etl 프로젝트 맨몸 python 금지 -> `uv run python` 사용 (메모리 feedback_use_uv_python). 예외: .venv\\Scripts\\python.exe(운영), py 런처, .claude/skills 스크립트."}}'
  exit 0
fi
exit 0
