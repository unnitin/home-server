-- Send one iMessage from this Mac's Messages app (homelab/adapters/imessage.py).
--
--     osascript send_imessage.applescript RECIPIENT TEXT
--
-- RECIPIENT is a phone number (+15551234567) or an Apple ID email. The text is
-- an argument, never code. The first run asks, on the Mac's screen, to let the
-- program running it control Messages.
on run argv
	if (count of argv) is not 2 then error "usage: send_imessage.applescript RECIPIENT TEXT"
	set recipientAddress to item 1 of argv
	set messageText to item 2 of argv
	tell application "Messages"
		set imessageAccount to first account whose service type is iMessage
		try
			send messageText to participant recipientAddress of imessageAccount
		on error
			-- older Messages: a buddy, not a participant
			send messageText to buddy recipientAddress of imessageAccount
		end try
	end tell
	return "sent"
end run
