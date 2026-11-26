-- StopAndGo client updater.
--
-- The installer records where the StopAndGo git clone lives. Shortly after mpv
-- starts, this script fetches that clone in the background. When upstream has
-- new commits touching the client, it asks before pulling (fast-forward only)
-- and re-running the installer. Offline or failed checks stay silent unless
-- the check was started by hand.

local mp = require("mp")
local options = require("mp.options")
local utils = require("mp.utils")
local msg = require("mp.msg")

local opts = {
    -- Written by the installer into script-opts/stopandgo-update.conf.
    repo_dir = "",
    git = "git",
    check_on_start = true,
    start_delay = 5,
    prompt_seconds = 30,
    -- Optional key for a manual check. Blank means script-binding only:
    -- stopandgo-update/check-update
    check_key = "",
}
options.read_options(opts, "stopandgo-update")

local is_windows = package.config:sub(1, 1) == "\\"

-- Only commits that change what gets installed trigger a prompt.
local client_paths = { "client", "macos/install-client.sh", "windows/install.ps1" }

local state = {
    busy = false,
    prompting = false,
    prompt_timer = nil,
    checked_on_start = false,
}

local overlay = mp.create_osd_overlay("ass-events")
overlay.res_x = 1280
overlay.res_y = 720
-- Above the library picker (z = 1000) so the prompt is never hidden.
overlay.z = 2000
local mono_font = is_windows and "\\fnConsolas" or "\\fnMenlo"

local function ass_escape(value)
    return tostring(value):gsub("\\", "\\e"):gsub("{", "\\{"):gsub("}", "\\}")
end

local function first_line(text)
    local line = tostring(text or ""):gsub("^%s+", ""):match("[^\r\n]*") or ""
    if line == "" then
        return "unknown error"
    end
    return line
end

local function show_box(title, detail)
    overlay.data = table.concat({
        "{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H111111&\\1a&H10&\\p1}m 290 560 l 990 560 990 660 290 660{\\p0}",
        string.format("{\\pos(320,592)\\an4\\bord0\\shad0%s\\fs20\\b1\\1c&HEAEAEA&}%s",
            mono_font, ass_escape(title)),
        string.format("{\\pos(320,630)\\an4\\bord0\\shad0%s\\fs15\\1c&H999999&}%s",
            mono_font, ass_escape(detail)),
    }, "\n")
    overlay:update()
end

local function hide_box()
    overlay:remove()
end

local function notify(message, seconds)
    msg.info(message)
    mp.osd_message("StopAndGo: " .. message, seconds or 4)
end

local function run(args, callback)
    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args,
    }, function(success, result, error_message)
        local ok = success and result ~= nil and result.status == 0
        local stdout = result and result.stdout or ""
        local stderr = result and result.stderr or ""
        if stderr == "" then
            stderr = error_message or (result and ("exit status " .. tostring(result.status))) or "failed"
        end
        callback(ok, stdout, stderr)
    end)
end

local function git_args(...)
    -- BatchMode makes SSH fail fast instead of waiting for a password prompt
    -- that nobody can answer from inside mpv.
    local args = {
        opts.git, "-C", opts.repo_dir,
        "-c", "core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=10",
    }
    for _, value in ipairs({ ... }) do
        table.insert(args, value)
    end
    return args
end

local function installer_args()
    if is_windows then
        local config_dir = mp.command_native({ "expand-path", "~~/" })
        return {
            "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", utils.join_path(opts.repo_dir, "windows\\install.ps1"),
            "-UpdateOnly", "-ConfigDir", config_dir,
        }
    end
    return { "sh", utils.join_path(opts.repo_dir, "macos/install-client.sh") }
end

local prompt_bindings = { "stopandgo-update-yes", "stopandgo-update-no", "stopandgo-update-esc" }

local function close_prompt()
    state.prompting = false
    if state.prompt_timer then
        state.prompt_timer:kill()
        state.prompt_timer = nil
    end
    for _, name in ipairs(prompt_bindings) do
        mp.remove_key_binding(name)
    end
    hide_box()
end

local function apply_update()
    close_prompt()
    state.busy = true
    show_box("Updating StopAndGo...", "git pull --ff-only, then reinstalling the mpv scripts")
    run(git_args("pull", "--ff-only", "--quiet"), function(pulled, _, pull_error)
        if not pulled then
            state.busy = false
            hide_box()
            notify("update not applied, nothing was changed\n" .. first_line(pull_error), 8)
            return
        end
        run(installer_args(), function(installed, _, install_error)
            state.busy = false
            hide_box()
            if installed then
                notify("client updated\nquit and reopen mpv to load the new version", 10)
            else
                notify("code was pulled but the installer failed\n" .. first_line(install_error), 10)
            end
        end)
    end)
end

local function decline_update()
    close_prompt()
    notify("update skipped", 2)
end

local function show_prompt(count, summary)
    msg.info(string.format("prompting: %d client update(s), latest: %s", count, summary))
    state.prompting = true
    local noun = count == 1 and "update" or "updates"
    show_box(
        string.format("StopAndGo client: %d new %s", count, noun),
        string.format("%s     y update   n skip", summary)
    )
    mp.add_forced_key_binding("y", "stopandgo-update-yes", apply_update)
    mp.add_forced_key_binding("n", "stopandgo-update-no", decline_update)
    mp.add_forced_key_binding("ESC", "stopandgo-update-esc", decline_update)
    state.prompt_timer = mp.add_timeout(tonumber(opts.prompt_seconds) or 30, close_prompt)
end

local function check(manual)
    if state.busy or state.prompting then
        return
    end
    if opts.repo_dir == "" then
        if manual then
            notify("updater not configured; re-run the installer from your clone", 6)
        end
        return
    end

    state.busy = true
    local function finish(message)
        state.busy = false
        if manual and message then
            notify(message, 5)
        elseif message then
            msg.verbose(message)
        end
    end

    if manual then
        notify("checking for client updates...", 2)
    end

    run(git_args("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"), function(has_upstream, upstream)
        if not has_upstream then
            finish("the clone's current branch has no upstream to update from")
            return
        end
        upstream = upstream:gsub("%s+$", "")
        run(git_args("fetch", "--quiet"), function(fetched, _, fetch_error)
            if not fetched then
                -- Usually just offline; only mention it when asked.
                finish("could not reach GitHub: " .. first_line(fetch_error))
                return
            end
            local count_args = git_args("rev-list", "--count", "HEAD..@{u}", "--")
            for _, path in ipairs(client_paths) do
                table.insert(count_args, path)
            end
            run(count_args, function(counted, output, count_error)
                local count = tonumber((output or ""):match("%d+"))
                if not counted or not count then
                    finish("update check failed: " .. first_line(count_error))
                    return
                end
                if count == 0 then
                    finish("client is up to date (" .. upstream .. ")")
                    return
                end
                local log_args = git_args("log", "-1", "--format=%s", "HEAD..@{u}", "--")
                for _, path in ipairs(client_paths) do
                    table.insert(log_args, path)
                end
                run(log_args, function(_, subject)
                    state.busy = false
                    local summary = first_line(subject)
                    if summary == "unknown error" then
                        summary = upstream
                    end
                    if #summary > 44 then
                        summary = summary:sub(1, 43) .. "…"
                    end
                    show_prompt(count, summary)
                end)
            end)
        end)
    end)
end

mp.add_key_binding(opts.check_key ~= "" and opts.check_key or nil, "check-update", function()
    check(true)
end)
mp.register_script_message("stopandgo-check-update", function()
    check(true)
end)

if opts.check_on_start then
    mp.add_timeout(tonumber(opts.start_delay) or 5, function()
        if not state.checked_on_start then
            state.checked_on_start = true
            check(false)
        end
    end)
end
