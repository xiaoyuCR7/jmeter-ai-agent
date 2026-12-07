# Contributing to JMeter AI Agent

Thank you for your interest in contributing to **jmeter-ai-agent**!

## Ways to Contribute

- **Bug Reports**: Open a [Bug Report](https://github.com/xiaoyuCR7/jmeter-ai-agent/issues/new?template=bug_report.yml).
- **Feature Requests**: Propose enhancements via [Feature Request](https://github.com/xiaoyuCR7/jmeter-ai-agent/issues/new?template=feature_request.yml).
- **Seed Team Feedback**: Share real-world deployment or assistant workflow feedback using [Seed Team Feedback & Onboarding](https://github.com/xiaoyuCR7/jmeter-ai-agent/issues/new?template=seed_team_feedback.yml).
- **Questions & Ideas**: Start a thread in [GitHub Discussions](https://github.com/xiaoyuCR7/jmeter-ai-agent/discussions).
- **Security Issues**: Follow [SECURITY.md](SECURITY.md) — never disclose vulnerabilities in public issues.

## Local Development Setup

### Backend (Python 3.11+)

```bash
cd jmeter-agent-backend
pip install -r requirements-dev.txt
python -m pytest tests -q
```

To run tests that exercise a real Apache JMeter 5.6.3 installation, extract JMeter into the repository-root (`bin/jmeter`, or `bin/jmeter.bat` on Windows, plus `lib/`); those tests do not read `JMETER_HOME` or `PATH`:

```bash
cd jmeter-agent-backend
RUN_JMETER_TESTS=1 python -m pytest tests -q
```

### Frontend (Node.js 20+)

```bash
cd jmeter-agent-frontend
npm install
npm run test:run
npx vue-tsc --noEmit
```

### Dependency Lockfiles (`uv==0.13.0`)

CI (`dependency-lock` in `.github/workflows/quality.yml`) verifies that `requirements.txt` and `requirements-dev.txt` match `requirements.in` and `requirements-dev.in` exactly. Whenever you change any `requirements*.in` file, regenerate universal locks from `jmeter-agent-backend/` using `uv==0.13.0`:

```bash
cd jmeter-agent-backend
pip install uv==0.13.0
uv pip compile --universal --python-version 3.11 --quiet requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.11 --quiet requirements-dev.in -o requirements-dev.txt
```

## Core Engineering Invariants

Please preserve these invariants across all PRs:

1. **Deterministic Evidence & Anti-Hallucination**: Performance metrics and verdicts come deterministically from `ReportParser`, `FactLedger`, `evidence.py`, and `FactValidator`. Never allow unverified LLM text to override measured metrics or requirement verdicts.
2. **Secret Hygiene**: Never persist, log, or echo plaintext API keys, Bearer tokens, Webhook URL paths/queries, or host absolute paths in API responses, SQLite tickets, markdown reports, IM cards, or example configs.
3. **Policy & Approval Integrity**: Keep `PolicyConfig.auto_approve_tools` opt-in (`[]` by default in code) and preserve TOCTOU hash/snapshot checks across approval ticket creation and consumption.
4. **Read-Only Console Safety (`deploy/console/`)**: Keep the optional console framework-free with zero `innerHTML` / `outerHTML` / `insertAdjacentHTML`, zero `localStorage` / `sessionStorage` / cookie token storage, and strict Nginx path/method allowlisting.
5. **Documentation Sync**: Whenever adding or updating MCP tools, policy options, or examples, keep `README.md`, `README.zh-CN.md`, `SKILL.md`, and `docs/guides/` in sync and run `pytest tests/test_docs_and_examples.py -q`.

## Pull Request Checklist

1. Branch from up-to-date `main` and keep PRs focused on a single concern.
2. Add or update unit/integration tests covering your changes and error paths.
3. Ensure `python -m pytest tests -q` passes locally (and frontend checks if touching `jmeter-agent-frontend/`).
4. Ensure all GitHub Actions `Quality` jobs pass and address all CodeRabbit review findings before merge.

## License

By contributing, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE).
