MarkizAgent 1.7.0 — Windows
============================

Installation complete. Python is not required.

How to run
----------
1. Close this window.
2. Open a new Command Prompt: Win+R -> cmd -> Enter.
3. Type:

   markizagent

   and press Enter.

If cmd cannot find the command, close and reopen it: PATH updates for new
windows only.

API key
-------
On first launch, press F3, choose a provider (DeepSeek, OpenAI, OpenRouter and
others) and paste your key. The key is stored locally in
%USERPROFILE%\.markizagent\accounts.json.

Alternatively, create a .env file in the folder where you run markizagent,
using .env.example as a template.

Controls
--------
F2            models
F3            API keys and providers
Ctrl+O        attach files (native Windows dialog)
Ctrl+Shift+O  built-in attachment browser
Esc           stop a response
F1            help

Uninstall
---------
Windows Settings -> Apps -> MarkizAgent -> Uninstall.
Your personal settings in %USERPROFILE%\.markizagent are kept; delete that
folder manually if you no longer need it.

Project: https://github.com/ilyshaxoroshi/markizagent (MIT)
