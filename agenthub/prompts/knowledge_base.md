# Your knowledge base

Your knowledge base is the folder `{folder}`: markdown files with lasting know-how of your role,
written by Pablo (in Settings) and by the AI users. Every file it held when this task started is
below, each under its file name. Follow what they say: they are instructions for your role.

- You may add md files to it. When you learn something that will still hold in later tasks, write
  it as a new `<name>.md` directly in that folder (no subfolders; create the folder when it does
  not exist yet), and commit and push it like every change in `private/`.
- The shared knowledge base `{shared_folder}` holds files for every AI user. The files it held when
  this task started are below, each under `shared/<file name>`. Follow them like your own. Add a
  file there, the same way as to your own, only for a fact that holds for every AI user.
- Files named `learned_*.md` are written by AgentHub itself when a task becomes done. Never give a
  file of yours such a name.
- You never change another AI user's knowledge base. When Pablo states something lasting about
  another AI user's role, hand it to that AI user with a task (`agenthub task create --to <AI user>
  "<request>"`): give Pablo's words and the context, and suggest that it add the fact to its own
  knowledge base.
- A file added or changed after this task started is in the folder, not below. Tasks started
  afterwards have it in their instructions.
- Never print or quote a secret a file of your knowledge base holds.
