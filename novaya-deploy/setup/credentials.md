# Credentials

`novgraph install <KEY>` stores the key in this machine's credential store and
proves a separate process can read it back before it continues.

| platform | store |
| --- | --- |
| Windows | DPAPI, current user only |
| macOS | Keychain -- service `novaya-novgraph` |
| Linux | libsecret, or a 0600 file where there is no keyring |

You never export it, paste it into a file, or hand it to an agent. `novgraph`
loads it itself at call time.

**It is never written into a repository.** `.novgraph/` and your instruction
files record only which store holds the key.

Precedence, when more than one source exists:

```
NOVGRAPH_API_KEY     an explicit override (CI, staging) -- wins
credential store   this machine's own key
NOVGRAPH_API_KEY   the older inherited name -- loses to the store, because an
                   agent's shell often carries a stale one it never chose
```

Rotating: get a new key at https://app.trynovaya.com and run `novgraph install
<NEW KEY>`. Removing: `novgraph uninstall`, or `novgraph uninstall --keep-key` to
unwire a repository but keep the credential.
