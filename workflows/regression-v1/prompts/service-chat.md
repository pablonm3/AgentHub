The coding harness paused run ${run_id} before step ${asking_step} because a service the project's steps need is down (${reason}). AgentHub shows this to the human (Pablo): his replies reach you as ticket comments, and your replies reach him the same way.

${question}

Context:
- worktree: ${worktree} (branch ${branch} from ${base_branch})
- project instructions, including how the dev server and the database are reached: ${agentsmd}
- output of every start of the service: the `.log` file of its name in ${services_dir}
- decision file, written by the orchestrator with the question: ${decision_file}

How to work:
1. Read the output in the question and AGENTS.md, diagnose the cause, and explain it to the human in two or three sentences.
2. Propose the fix. Typical causes: the server the service connects to is off or cannot be reached from this machine, an SSH key is missing, another process holds the local port. Do not start the service yourself: the orchestrator starts it when the run resumes and stops it when no run needs it. Do not edit the worktree code and do not change `harness.yaml` or the harness skills; if the service's commands are wrong, say exactly what should change and let the human edit them.
3. When the human confirms the cause is fixed, fill in ${decision_file}: set `answered: true` in its frontmatter and keep the other fields, and put a one-paragraph record of the cause and the fix under `## Answer`. Write it last and never earlier, then run `agenthub harness resume ${run_id}`: the orchestrator starts the service and goes on with step ${asking_step}. End your reply with one short line saying so.
4. Until then the run stays paused; leave the file at `answered: false` and do not resume.
