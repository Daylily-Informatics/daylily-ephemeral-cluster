#!/bin/bash

# Define the public and active reference runtime-asset paths.
REF_PATH="${DAYLILY_REFERENCE_REMOTE:?Set DAYLILY_REFERENCE_REMOTE to the reference destination}"
ACTIVE_PATH="${DAYLILY_ACTIVE_REMOTE:?Set DAYLILY_ACTIVE_REMOTE to the active destination}"

# List of files to copy
FILES=(
    "sbatch"
)

# Iterate over the files and copy each one using rclone
for file in "${FILES[@]}"; do
    if [[ -f "$file" ]]; then
        echo "Copying $file to $REMOTE_PATH..."
        rclone copy "$file" "$REF_PATH"

        if [[ $? -eq 0 ]]; then
            echo "Successfully copied $file $REF_PATH."
        else
            echo "Failed to copy $file $REF_PATH ."
            exit 2
        fi

        rclone copy "$file" "$ACTIVE_PATH"
        if [[ $? -eq 0 ]]; then
            echo "Successfully copied $file to $ACTIVE_PATH."
        else
            echo "Failed to copy $file to $ACTIVE_PATH."
            exit 2
        fi
    else
        echo "File $file not found, skipping."
        exit 2
    fi
done

# List the contents of the remote ref directory
echo "Listing contents of $REF_PATH..."
rclone ls "$REF_PATH"

# List the contents of the remote active directory
echo "Listing contents of $ACTIVE_PATH..."
rclone ls "$ACTIVE_PATH"


