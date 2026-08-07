.PHONY: help up dash down logs demo demo-duplicate demo-failure demo-employee \
        demo-form demo-form-unmapped \
        demo-contractor demo-verify documents prove-idempotency \
        report report-blocked report-hallucination reports \
        reset state runs dlq metrics dev dev-mock hosted verify-deploy \
        test lint check clean

# Every target below works against a deployed instance too:
#
#   make report MISE_URL=https://mise-xxxx.onrender.com \
#               MOCK_URL=https://mise-xxxx.onrender.com/mock-api
#
# …or just `make hosted` to set both, since the hosted deployment serves the
# mock vendor APIs from its own /mock-api mount (ADR-0008).
MISE_URL ?= http://localhost:8080
MOCK_URL ?= http://localhost:8081

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

up:  ## Start the app and the mock vendor APIs
	docker compose up --build

dash:  ## Print the dashboard URL
	@echo "$(MISE_URL)"

down:  ## Stop everything
	docker compose down

logs:  ## Tail the app log
	docker compose logs -f app

dev:  ## Run locally without Docker (needs the mock server on :8081)
	MOCK_BASE_URL=http://localhost:8081 uvicorn app.main:app --reload --port 8080

dev-mock:  ## Run the mock server locally without Docker
	uvicorn mock.server:app --reload --port 8081

demo:  ## Send one signed intake webhook
	python3 scripts/send_intake.py --url $(MISE_URL)

demo-duplicate:  ## Send the same webhook 5x concurrently — expect exactly 1 run
	python3 scripts/send_intake.py --url $(MISE_URL) --repeat 5

demo-failure:  ## Break a step permanently and watch it dead-letter and alert
	@curl -s -XPOST $(MOCK_URL)/_mock/failures \
		-d '{"target":"monday.create_item","mode":"graphql_error","times":-1}' >/dev/null
	@python3 scripts/send_intake.py --url $(MISE_URL)
	@echo "\nWatch it fail:  make logs   |   inspect it:  $(MISE_URL)  or  make dlq"

demo-form:  ## Post a real Typeform payload through the bridge — prose labels in, slugs out
	python3 scripts/send_form.py --url $(MISE_URL)

demo-form-unmapped:  ## Tick a service nobody mapped — expect a 400 naming it, not a dropped service
	python3 scripts/send_form.py --url $(MISE_URL) --unmapped

demo-employee:  ## Onboard a new hire — the second workflow, same engine
	python3 scripts/send_intake.py --url $(MISE_URL) --workflow employee_onboarding

demo-contractor:  ## The same hire as a contractor: 3 steps skip, W-9 replaces I-9/W-4
	python3 scripts/send_intake.py --url $(MISE_URL) --workflow employee_onboarding \
		--set employment_type=contractor --set employee_name="Dana Okafor"

demo-verify:  ## Upload a signed form and an unsigned one — the assist differs, the status does not
	@python3 scripts/upload_document.py --url $(MISE_URL)
	@python3 scripts/upload_document.py --url $(MISE_URL) --variant unsigned
	@python3 scripts/upload_document.py --url $(MISE_URL) --variant scan

documents:  ## What every open collection is still waiting for
	@curl -s $(MISE_URL)/metrics \
		| python3 -c "import json,sys; d=json.load(sys.stdin)['documents']; \
		print('outstanding %(outstanding)s · received %(received)s · verified %(verified)s · sent back %(rejected)s' % d)"

prove-idempotency:  ## The scripted proof: 4 routes to a duplicate, 0 duplicates
	python3 scripts/prove_idempotency.py --url $(MISE_URL) --mock-url $(MOCK_URL)

report:  ## Generate a monthly report from validated metrics
	@python3 scripts/generate_report.py --url $(MISE_URL) --mock-url $(MOCK_URL)

report-blocked:  ## The better demo: metrics are missing, so it refuses to write one
	@python3 scripts/generate_report.py --url $(MISE_URL) --mock-url $(MOCK_URL) \
		--client the-copper-kettle --name "The Copper Kettle"

report-hallucination:  ## Make the model invent a number and watch the check catch it
	@python3 scripts/generate_report.py --url $(MISE_URL) --mock-url $(MOCK_URL) \
		--client casa-verde --name "Casa Verde Cantina" --hallucinate

reports:  ## List reports and their validation state
	@curl -s $(MISE_URL)/api/reports | python3 -m json.tool

state:  ## What the mock vendors think exists
	@curl -s $(MOCK_URL)/_mock/state | python3 -m json.tool

runs:  ## List runs
	@curl -s $(MISE_URL)/api/runs | python3 -m json.tool

dlq:  ## Open dead letters
	@curl -s $(MISE_URL)/api/dead-letters | python3 -m json.tool

metrics:  ## Operational counters
	@curl -s $(MISE_URL)/metrics | python3 -m json.tool

telegram-chat-id:  ## Print the chat ID for TELEGRAM_BOT_TOKEN (message the bot first)
	@test -n "$(TELEGRAM_BOT_TOKEN)" || \
		{ echo "Set TELEGRAM_BOT_TOKEN=... first, then send your bot any message."; exit 1; }
	@curl -s "https://api.telegram.org/bot$(TELEGRAM_BOT_TOKEN)/getUpdates" \
		| python3 -c "import json,sys; \
		ids={str(u['message']['chat']['id']) for u in json.load(sys.stdin).get('result',[]) if 'message' in u}; \
		print('\n'.join(ids) or 'No messages yet — send your bot a message, then re-run.')"

reset:  ## Clear mock vendor state and injected failures
	@curl -s -XPOST $(MOCK_URL)/_mock/reset | python3 -m json.tool

verify-deploy:  ## Check a deployed instance end to end before sending the link
	@python3 scripts/verify_deployment.py --url $(MISE_URL)

hosted:  ## Print the env for pointing every target at the deployed instance
	@echo 'export MISE_URL=https://your-service.onrender.com'
	@echo 'export MOCK_URL=$$MISE_URL/mock-api'
	@echo '# then: make report | make report-blocked | make verify-deploy'

test:  ## Run the test suite
	python3 -m pytest -q

lint:  ## Lint the way CI does
	python3 -m ruff check .

check: lint test  ## Everything CI runs except the idempotency proof

clean:  ## Remove the local database
	rm -rf data/
