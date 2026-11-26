CREATE TABLE file_recycle_receipts (
    operation_id INTEGER NOT NULL,
    image_id INTEGER NOT NULL,
    trash_path TEXT NOT NULL,
    PRIMARY KEY (operation_id, image_id),
    FOREIGN KEY (operation_id, image_id)
        REFERENCES file_operation_items(operation_id, image_id) ON DELETE CASCADE
);
