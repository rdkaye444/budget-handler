PYTHON ?= python3
VALID_MONTHS := 1 2 3 4 5 6 7 8 9 01 02 03 04 05 06 07 08 09 10 11 12

.DEFAULT_GOAL := month
.PHONY: month

# Make treats the argument in "make month 11" as a second target.
ifeq ($(firstword $(MAKECMDGOALS)),month)
month_argument := $(word 2,$(MAKECMDGOALS))
ifneq ($(strip $(word 3,$(MAKECMDGOALS)) $(filter-out $(VALID_MONTHS),$(month_argument))),)
$(error Usage: make month [1-12])
endif
ifneq ($(month_argument),)
.PHONY: $(month_argument)
$(month_argument): month
	@:
endif
endif

month:
	@set -e; \
	month="$(month_argument)"; \
	if [ -z "$$month" ]; then \
		period=$$(date +%Y-%m); \
	else \
		case "$$month" in [1-9]) month="0$$month";; esac; \
		period="$$(date +%Y)-$$month"; \
	fi; \
	exec $(PYTHON) src/prepare_budget_upload.py --from-drive --interactive --month "$$period"
