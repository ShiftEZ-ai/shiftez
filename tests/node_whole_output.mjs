// Loaded before every script a test hands to Node (conftest.py). A pipe takes only part of a long text at a time, and a
// script that prints and exits at once would lose the rest. Here each print waits until the reader has taken all of it.
if (process.execArgv.some(flag => flag === '-e' || flag.startsWith('--input-type')))
  for (const stream of [process.stdout, process.stderr]) stream._handle?.setBlocking?.(true);
