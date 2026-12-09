-- What's new on the Zendesk ticket since the shop last read it.
--
-- The ticket page reads the ticket's comments from Zendesk each time it opens.
-- A customer's reply or a CS note that came in after the ticket joined the
-- queue is shown at the top of the page until a signed-in tech presses
-- "Mark as read". These two numbers say how far the shop has read:
--
--   zd_read_comment_id  the newest Zendesk comment marked read (NULL = none
--                       yet: everything after added_at is new)
--   zd_read_event_id    the newest 'zendesk' event (ticket fields changed in
--                       Zendesk, found when the page opened) marked read
--
-- The portal's own posts never count as new. Safe to run again.

ALTER TABLE repair.rma ADD COLUMN IF NOT EXISTS zd_read_comment_id bigint;
ALTER TABLE repair.rma ADD COLUMN IF NOT EXISTS zd_read_event_id integer;

-- New event kinds: 'zendesk' = ticket fields changed in Zendesk (old and new
-- values in detail.changes); 'read' = a tech marked the new comments and
-- changes read.
ALTER TABLE repair.event DROP CONSTRAINT IF EXISTS event_kind_check;
ALTER TABLE repair.event ADD CONSTRAINT event_kind_check
    CHECK (kind IN ('added', 'stage', 'action', 'note', 'delivery', 'report', 'intake', 'zendesk', 'read'));
