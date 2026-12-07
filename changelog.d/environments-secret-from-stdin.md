bump: patch

The `zeo_core.integrations.environments` CLI now reads a `--secret` credential
from one line of piped standard input when it is not a terminal, so
`pbpaste | python -m zeo_core.integrations.environments ... --secret KIT_API_KEY -- app`
works. A terminal still gets the hidden prompt, and the rest of the pipe is left
for the wrapped command.
