export interface GithubReleaseAsset {
	name: string;
	browser_download_url: string;
}

export const otaAssetErrorMessage =
	'Expected exactly one OTA firmware file named {filename}, found {count}. Upload the matching OTA firmware manually or build from sources.';

type OTAAssetSelection =
	| { ok: true; asset: GithubReleaseAsset }
	| { ok: false; params: { filename: string; count: number } };

export function selectOTAAsset(
	assets: readonly GithubReleaseAsset[],
	target: string,
	tag: string
): OTAAssetSelection {
	const version = tag.replace(/^v/, '');
	const filename = `edge_switch_actuator_${target}_${version}_ota.bin`;
	const matches = assets.filter((asset) => asset.name === filename);
	if (matches.length !== 1) {
		return { ok: false, params: { filename, count: matches.length } };
	}
	return { ok: true, asset: matches[0] };
}
