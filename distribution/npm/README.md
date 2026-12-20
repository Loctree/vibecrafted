# Vibecrafted npm launcher

On macOS or Linux, install Vibecrafted from [vibecrafted.io](https://vibecrafted.io)
and make sure `vibecrafted` is on your PATH. With Node.js 22 or later:

```sh
npm install --global vibecrafted
vibecrafted-npm --version
```

npm installs the `vibecrafted-npm` command. It forwards arguments to the
`vibecrafted` executable on PATH and reports the installed runtime's version.
The site installer owns runtime installation, updates, and signature and
checksum verification. Its PowerShell installer is the entry point on Windows.
