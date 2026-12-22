/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
/**
 * One pre-composed chip rendered in the framed Web UI's idle state.
 *
 * ``needs_tab`` records whether the verb acts on the active tab, so the
 * chip row knows when a tap requires tab context relayed by the extension.
 */
export type VerbChip = {
    name: string;
    label: string;
    question: string;
    needs_tab: boolean;
};

