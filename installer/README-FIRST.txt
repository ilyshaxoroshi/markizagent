MarkizAgent 1.9.5 — Windows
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

Providers and keys
------------------
MarkizAgent reuses the providers, models and keys already configured in
OpenCode. Press F2 to pick a model — you do not need to paste keys again and
you do not need a MARKIZ_API_KEY. If you are signed in to OpenCode, the
free-models section is included automatically and a fresh install starts on
big-pickle.

F3 is optional. Use it only when you want to add a provider that OpenCode does
not know about. Those keys are stored locally in
%USERPROFILE%\.markizagent\accounts.json.

An optional .env file works too (see .env.example), but it is not required when
OpenCode is configured.

Controls
--------
F2            models
F3            optional provider manager
F4            real-time voice input (microphone; press again to stop)
Ctrl+O        attach files (native Windows dialog)
Ctrl+Shift+O  built-in attachment browser
Esc           stop a response
F1            help

The first voice input downloads the small Russian/English Vosk model (~46 MB)
once into %USERPROFILE%\.markizagent\models. After that, dictation is local and
works offline.

Uninstall
---------
Windows Settings -> Apps -> MarkizAgent -> Uninstall.
Your personal settings in %USERPROFILE%\.markizagent are kept; delete that
folder manually if you no longer need it.

Project: https://github.com/ilyshaxoroshi/markizagent (MIT)
