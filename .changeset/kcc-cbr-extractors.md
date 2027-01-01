---
"comicarr": patch
---

The Docker image now includes the archive extractors Kindle Comic Converter actually calls (`7z`, `bsdtar`, and a real `unrar`), so leftover CBR/RAR5 files can be converted for Kindle Colorsoft. `unrar-free` could not decode those archives.
