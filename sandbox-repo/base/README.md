# agentware-sandbox

A tiny Python project used to demo the [Agentware PR agent](https://github.com/DE9856/agentware).
Every pull request opened here is reviewed by the agent: it reads the diff, runs the
tests in a sandbox, leaves line comments, and pushes trivial fixes to the PR branch.

```bash
pip install -r requirements.txt
pytest
```
