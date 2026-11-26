-- Server-side exports for movies loaded through StopAndGo.

local mp = require("mp")
local options = require("mp.options")
local utils = require("mp.utils")

local opts = {
    clip_key = "5",
    screenshot_key = "s",
    seconds = 15,
    server_url = "http://127.0.0.1:8765",
    token = "",
    timeout = 30,
}
options.read_options(opts, "clip-last")

local screenshot_number = 0
math.randomseed(os.time())
local path_separator = package.config:sub(1, 1)

local function temporary_directory()
    local directory = os.getenv("TEMP") or os.getenv("TMP") or os.getenv("TMPDIR") or "/tmp"
    return directory:gsub("[/\\]+$", "")
end

local function api_url(path)
    return opts.server_url:gsub("/+$", "") .. path
end

local function url_decode(value)
    return value:gsub("%%(%x%x)", function(hex)
        return string.char(tonumber(hex, 16))
    end)
end

local function url_encode(value)
    return value:gsub("([^%w%-_%.~])", function(character)
        return string.format("%%%02X", string.byte(character))
    end)
end

local function source_path()
    local current = mp.get_property("path", "")
    local encoded = current:match("/media/([^?]+)")
    if not encoded then
        return nil
    end
    return url_decode(encoded)
end

-- The primary subtitle track currently on screen, or nil when subtitles are
-- off or hidden. This is what gets burned into clips and screenshots.
local function active_subtitle()
    if not mp.get_property_bool("sub-visibility", true) then
        return nil
    end
    for _, track in ipairs(mp.get_property_native("track-list") or {}) do
        local main = track["main-selection"]
        if track.type == "sub" and track.selected and (main == nil or main == 0) then
            return track
        end
    end
    return nil
end

local text_subtitle_formats = { srt = true, ass = true, ssa = true, vtt = true }

local function read_external_subtitle(filename)
    if not filename or filename:match("^%a[%w+.-]*://") then
        return nil, nil
    end
    local extension = (filename:match("%.([%w]+)$") or ""):lower()
    if not text_subtitle_formats[extension] then
        return nil, nil
    end
    local handle = io.open(filename, "rb")
    if not handle then
        return nil, nil
    end
    local content = handle:read(6 * 1024 * 1024 + 1)
    handle:close()
    if not content or #content > 6 * 1024 * 1024 then
        return nil, nil
    end
    return content, extension
end

-- Adds the subtitle fields of a clip request. Returns a short description of
-- what will be burned in, or nil plus a reason when it cannot be.
local function add_subtitle_fields(request)
    local track = active_subtitle()
    if not track then
        return nil
    end
    request.subtitle_delay = mp.get_property_number("sub-delay", 0)
    local label = track.title or track.lang or ("track " .. tostring(track.id))
    if track.external then
        local content, format = read_external_subtitle(track["external-filename"])
        if not content then
            request.subtitle_delay = nil
            return nil, "external subtitle could not be sent"
        end
        request.subtitle_text = content
        request.subtitle_format = format
        return label
    end
    if track["ff-index"] == nil then
        request.subtitle_delay = nil
        return nil, "subtitle track has no stream index"
    end
    request.subtitle_stream = track["ff-index"]
    return label
end

local function curl(arguments, callback)
    local args = {
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--max-time", tostring(opts.timeout),
        "--header", "Accept: application/json",
    }
    if opts.token ~= "" then
        table.insert(args, "--header")
        table.insert(args, "Authorization: Bearer " .. opts.token)
    end
    for _, argument in ipairs(arguments) do
        table.insert(args, argument)
    end
    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args,
    }, callback)
end

local function parse_response(success, result, error_message)
    if not success or not result or result.status ~= 0 then
        local detail = result and result.stderr or error_message or "request failed"
        return nil, tostring(detail):gsub("%s+$", "")
    end
    local body, parse_error = utils.parse_json(result.stdout)
    if not body then
        return nil, tostring(parse_error or "invalid server response")
    end
    return body, nil
end

local function poll_clip(status_url, attempts)
    if attempts <= 0 then
        mp.osd_message("clip still running on server", 3)
        return
    end
    curl({ status_url }, function(success, result, error_message)
        local body, request_error = parse_response(success, result, error_message)
        if not body then
            mp.osd_message("clip status failed: " .. request_error, 4)
            return
        end
        if body.status == "complete" then
            mp.osd_message("clip saved on server\n" .. tostring(body.server_path), 4)
        elseif body.status == "failed" then
            mp.osd_message("clip failed: " .. tostring(body.error or "ffmpeg error"), 5)
        else
            mp.add_timeout(1, function()
                poll_clip(status_url, attempts - 1)
            end)
        end
    end)
end

local function save_clip()
    local relative = source_path()
    local position = mp.get_property_number("time-pos")
    if not relative or not position then
        mp.osd_message("server clips only work on StopAndGo movies", 3)
        return
    end
    local seconds = math.max(1, tonumber(opts.seconds) or 15)
    local request = {
        path = relative,
        ["end"] = position,
        duration = seconds,
    }
    local subtitle_label, subtitle_problem = add_subtitle_fields(request)
    local payload = utils.format_json(request)
    local note = ""
    if subtitle_label then
        note = "\nwith subtitles: " .. subtitle_label
    elseif subtitle_problem then
        note = "\nwithout subtitles (" .. subtitle_problem .. ")"
    end
    mp.osd_message(string.format("creating %.0fs clip on server...%s", seconds, note), 3)
    -- Send the body from a file: external subtitles can exceed argv limits.
    local body_file = string.format(
        "%s%sstopandgo-clip-%s-%d.json",
        temporary_directory(),
        path_separator,
        os.date("%Y%m%d-%H%M%S"),
        math.random(100000, 999999)
    )
    local handle = io.open(body_file, "wb")
    if not handle then
        mp.osd_message("clip request failed: could not write temporary file", 4)
        return
    end
    handle:write(payload)
    handle:close()
    curl({
        "--request", "POST",
        "--header", "Content-Type: application/json",
        "--data-binary", "@" .. body_file,
        api_url("/api/clips"),
    }, function(success, result, error_message)
        os.remove(body_file)
        local body, request_error = parse_response(success, result, error_message)
        if not body or not body.id then
            mp.osd_message("clip request failed: " .. tostring(request_error or "invalid job"), 4)
            return
        end
        mp.osd_message("clip queued on server", 2)
        local status_url = body.status_url or api_url("/api/export/jobs/" .. body.id)
        poll_clip(status_url, 300)
    end)
end

local function upload_screenshot(relative, file, pair, callback)
    local query = "?path=" .. url_encode(relative)
    if pair then
        query = query .. "&pair=" .. url_encode(pair)
    end
    curl({
        "--request", "POST",
        "--header", "Content-Type: image/png",
        "--data-binary", "@" .. file,
        api_url("/api/export/screenshot" .. query),
    }, function(success, result, error_message)
        os.remove(file)
        callback(parse_response(success, result, error_message))
    end)
end

-- Saves the current frame without subtitles and, when subtitles are showing,
-- a second copy of the same frame with them burned in.
local function save_screenshot()
    local relative = source_path()
    if not relative then
        mp.osd_message("server screenshots only work on StopAndGo movies", 3)
        return
    end
    screenshot_number = screenshot_number + 1
    local base = string.format(
        "%s%sstopandgo-screenshot-%s-%02d",
        temporary_directory(),
        path_separator,
        os.date("%Y%m%d-%H%M%S"),
        screenshot_number
    )
    local clean_file = base .. ".png"
    local subtitled_file = active_subtitle() and (base .. "-subtitles.png") or nil

    -- Pause while capturing so both images show exactly the same frame.
    local was_paused = mp.get_property_bool("pause", false)
    mp.set_property_bool("pause", true)
    local clean_ok, clean_error = mp.command_native({ "screenshot-to-file", clean_file, "video" }, false)
    local subtitled_ok = true
    if subtitled_file then
        subtitled_ok = mp.command_native({ "screenshot-to-file", subtitled_file, "subtitles" }, false)
    end
    mp.set_property_bool("pause", was_paused)

    if clean_ok == false then
        os.remove(clean_file)
        if subtitled_file then os.remove(subtitled_file) end
        mp.osd_message("screenshot failed: " .. tostring(clean_error), 4)
        return
    end
    if subtitled_file and subtitled_ok == false then
        os.remove(subtitled_file)
        subtitled_file = nil
    end

    mp.osd_message(subtitled_file and "uploading screenshots..." or "uploading screenshot...", 2)
    upload_screenshot(relative, clean_file, nil, function(body, request_error)
        if not body then
            if subtitled_file then os.remove(subtitled_file) end
            mp.osd_message("screenshot upload failed: " .. request_error, 4)
            return
        end
        if not subtitled_file then
            mp.osd_message("screenshot saved on server\n" .. tostring(body.server_path), 4)
            return
        end
        upload_screenshot(relative, subtitled_file, body.filename, function(pair_body, pair_error)
            if not pair_body then
                mp.osd_message(
                    "screenshot saved (subtitled copy failed: " .. pair_error .. ")\n"
                        .. tostring(body.server_path),
                    5
                )
                return
            end
            mp.osd_message(
                "screenshots saved on server (with + without subtitles)\n"
                    .. tostring(body.server_path),
                4
            )
        end)
    end)
end

mp.add_key_binding(opts.clip_key, "clip-last-server", save_clip)
mp.add_key_binding(opts.screenshot_key, "screenshot-server", save_screenshot)
