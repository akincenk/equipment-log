-- Equipment that has left the site. It keeps its history and can be reactivated.

ALTER TABLE equipment ADD COLUMN retired_on TEXT; -- NULL = in use
