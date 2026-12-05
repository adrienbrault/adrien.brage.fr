import curatedJson from "../data/projects.json";
import generatedJson from "../data/projects.generated.json";

export interface Project {
  repo: string;
  title: string;
  description: string;
  url: string;
  image?: string;
  imageWidth?: number;
  imageHeight?: number;
  stars: number;
  language?: string;
  pushedAt?: string;
  homepage?: string;
}

interface CuratedProject {
  repo: string;
  title?: string;
  blurb?: string;
  image?: string;
  url?: string;
}

interface GeneratedProject {
  description: string | null;
  stars: number;
  language: string | null;
  pushedAt: string | null;
  htmlUrl: string;
  homepage: string | null;
  image?: string | null;
  imageWidth?: number | null;
  imageHeight?: number | null;
}

const REPO_PATTERN = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

const curated = curatedJson as unknown as CuratedProject[];
const generated =
  (generatedJson as unknown as { projects?: Record<string, GeneratedProject> })
    .projects ?? {};

function fallbackName(repo: string): string {
  return repo.split("/").pop() ?? repo;
}

export const projects: Project[] = curated.map((entry) => {
  if (!REPO_PATTERN.test(entry.repo)) {
    throw new Error(`Invalid project repo: ${entry.repo}`);
  }

  const meta = generated[entry.repo];
  const overrideImage = entry.image?.trim() || undefined;

  return {
    repo: entry.repo,
    title: entry.title?.trim() || fallbackName(entry.repo),
    description: entry.blurb?.trim() || meta?.description?.trim() || "",
    url: entry.url?.trim() || meta?.htmlUrl || `https://github.com/${entry.repo}`,
    image: overrideImage || meta?.image || undefined,
    imageWidth: overrideImage ? undefined : meta?.imageWidth ?? undefined,
    imageHeight: overrideImage ? undefined : meta?.imageHeight ?? undefined,
    stars: meta?.stars ?? 0,
    language: meta?.language ?? undefined,
    pushedAt: meta?.pushedAt ?? undefined,
    homepage: meta?.homepage ?? undefined,
  };
});
