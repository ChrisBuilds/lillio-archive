on run argv
  set rootDir to do shell script "dirname \"$(dirname " & quoted form of (POSIX path of (path to me)) & ")\""
  set commandName to "verify-album"
  if (count of argv) > 0 then set commandName to item 1 of argv
  set prefix to "cd " & quoted form of rootDir & " && "
  if commandName is "verify-album" then
    set albumName to do shell script prefix & ".venv/bin/python -c 'from lillio_archive.config import load_config; print(load_config().photos_album)'"
    tell application "Photos"
      if exists album albumName then return "exists"
      return "missing"
    end tell
  else if commandName is "import-latest" then
    if (count of argv) < 2 then error "Provide the export directory."
    return do shell script prefix & ".venv/bin/lillio-archive import-photos --batch " & quoted form of (item 2 of argv)
  else
    error "Unknown command"
  end if
end run
